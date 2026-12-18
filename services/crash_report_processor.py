"""Process diagnostic reports under the shared maintenance lock.

An incoming file is the recovery record. Acknowledge it only after publishing
the original, the monthly event index and the human-readable summary. A retry
can therefore finish any interrupted step without recounting an event.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path
from typing import Callable

from rem_card.services.crash_reports import CRASH_SUBDIR_PARTS, validate_crash_payload


_INCOMING = re.compile(
    r"(?:(\d{4}-\d{2}-\d{2})_)?([0-9a-f]{32})\.json(?:\.processing\.[0-9]{1,10})?", re.ASCII
)
_INDEX = re.compile(r"crash-summary_([0-9]{4}(?:0[1-9]|1[0-2]))\.json")
_MAX_REPORT = 256 * 1024
_MAX_QUARANTINE = 2 * 1024 * 1024
_MAX_INDEX = 32 * 1024 * 1024
_LABELS = ("fingerprint", "event_type", "exception_type", "app_version", "role", "host")
_LOCATION = re.compile(r"[\w.-]{1,128}\.py:[0-9]{1,8} [\w.]{1,128}")


def is_incoming(name: str) -> bool:
    match = _INCOMING.fullmatch(name)
    if not match:
        return False
    try:
        if match[1]:
            date.fromisoformat(match[1])
        return True
    except ValueError:
        return False


def _check_path(path: Path, *, directory: bool = False) -> os.stat_result:
    info = path.lstat()
    valid = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not valid or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise OSError(f"Недопустимый путь диагностики {path.name}")
    return info


def _directory(root: Path, *parts: str) -> Path:
    for part in parts:
        root = root / part
        try:
            _check_path(root, directory=True)
        except FileNotFoundError:
            root.mkdir(exist_ok=True)
            _check_path(root, directory=True)
    return root


def _existing(path: Path) -> os.stat_result | None:
    try:
        return _check_path(path)
    except FileNotFoundError:
        return None


def _read(path: Path, info: os.stat_result, limit: int) -> bytes:
    if info.st_size > limit:
        raise ValueError(f"Файл превышает лимит {limit} байт")
    with path.open("rb") as stream:
        data = stream.read(info.st_size + 1)
        current = os.fstat(stream.fileno())
    if (len(data) != info.st_size or not os.path.samestat(info, current)
            or info.st_mtime_ns != current.st_mtime_ns):
        raise OSError("Файл изменился при чтении")
    return data


def _publish(path: Path, data: bytes, now: datetime, *, replace: bool = False) -> None:
    """Set retention time before publication. Never replace an archived original."""
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.utime(name, (now.timestamp(), now.timestamp()))
        if replace:
            _existing(path)  # Reject links even for the derived summaries.
            os.replace(name, path)
        elif os.name == "nt":
            os.rename(name, path)
        else:
            os.link(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def _label(value: object) -> str:
    return value if isinstance(value, str) and re.fullmatch(r"[\w.+-]{1,128}", value) else "unknown"


def _location(frames: list) -> str:
    for frame in reversed(frames):
        if not isinstance(frame, dict):
            continue
        filename = str(frame.get("file", "")).replace("\\", "/").rsplit("/", 1)[-1]
        value = f"{filename}:{frame.get('line')} {frame.get('function', '')}"
        if _LOCATION.fullmatch(value):
            return value
    return ""


def _event(data: bytes, report_id: str) -> dict[str, str]:
    if len(data) > _MAX_REPORT:
        raise ValueError("Размер отчёта превышает 256 КиБ")
    try:
        payload = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):
        raise ValueError("Некорректный JSON") from None
    ok, reason = validate_crash_payload(payload)
    if not ok:
        raise ValueError(reason)
    if payload["id"] != report_id:
        raise ValueError("ID отчёта расходится с именем файла")
    try:
        occurred = datetime.fromisoformat(str(payload["occurred_at"]).replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("Некорректная дата события") from None
    # A retry after an interrupted outbox acknowledgement gets a new sent_at.
    payload.pop("sent_at", None)
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return {
        "digest": hashlib.sha256(canonical.encode("ascii")).hexdigest(),
        "time": occurred.isoformat(timespec="seconds"),
        "location": _location(payload["frames"]),
        **{key: _label(payload.get(key)) for key in _LABELS},
    }


def _build_summary(month: str, events: dict[str, dict[str, str]]) -> bytes:
    groups = defaultdict(list)
    for event in events.values():
        groups[event["fingerprint"]].append(event)
    lines = [
        f"# Диагностика RemCard за {month[:4]}-{month[4:]}", "",
        f"Обработано событий: {len(events)}", f"Групп ошибок: {len(groups)}", "",
    ]
    for key, group in sorted(groups.items(), key=lambda item: (-len(item[1]), item[0])):
        times = sorted(event["time"] for event in group)
        lines.extend([
            f"## {key}", "", f"Повторений: {len(group)}",
            f"- Событие: {group[0]['event_type']}",
            f"- Тип исключения: {group[0]['exception_type']}",
            f"- Место ошибки: {group[0]['location'] or 'не указано'}",
            f"- Первое: {times[0]}", f"- Последнее: {times[-1]}", "",
            "| Версия | Роль | Рабочее место | Событий |", "|---|---|---|---:|",
        ])
        counts = Counter((e["app_version"], e["role"], e["host"]) for e in group)
        for (version, role, host), count in sorted(counts.items()):
            lines.append(f"| {version} | {role} | {host} | {count} |")
        lines.append("")
    return "\n".join(lines).encode("utf-8")


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Повторяющийся ключ в индексе")
        result[key] = value
    return result


def _read_index(path: Path, month: str) -> dict:
    events = json.loads(_read(path, _check_path(path), _MAX_INDEX), object_pairs_hook=_unique_keys)
    if not isinstance(events, dict) or not events:
        raise ValueError("Пустой или некорректный индекс")
    for report_id, event in events.items():
        if not re.fullmatch(r"[a-f0-9]{32}", report_id) or not _valid_index_event(event, month):
            raise ValueError("Некорректная запись в индексе")
    return events


def _load_indexes(summaries: Path) -> tuple[dict, dict, dict]:
    months, known, blocked = {}, {}, {}
    for path in summaries.iterdir():
        match = _INDEX.fullmatch(path.name)
        if not match:
            continue
        month = match[1]
        try:
            events = _read_index(path, month)
        except (OSError, ValueError, RecursionError) as exc:
            blocked[month] = f"{path.name}: {exc}"
            continue
        # Admit a month's IDs only after validating the entire index.
        for report_id, event in events.items():
            if report_id in known:
                for conflict in (known[report_id][0], month):
                    blocked[conflict] = f"crash-summary_{conflict}.json: один ID в разных месяцах"
            else:
                known[report_id] = (month, event["digest"])
        months[month] = events
    return months, known, blocked


def expired_index_warnings(summaries: Path) -> dict:
    """Keep damaged history protected even on a cleanup with no new inputs."""
    return _load_indexes(summaries)[2]


def _valid_index_event(event: object, month: str) -> bool:
    if not isinstance(event, dict) or not all(isinstance(value, str) for value in event.values()):
        return False
    try:
        timestamp = datetime.fromisoformat(event.get("time", ""))
    except ValueError:
        return False
    return bool(
        re.fullmatch(r"[a-f0-9]{64}", event.get("digest", ""))
        and timestamp.isoformat(timespec="seconds") == event["time"]
        and event["time"][:7].replace("-", "") == month
        and (not event.get("location") or _LOCATION.fullmatch(event["location"]))
        and "location" in event
        and all(_label(event.get(key)) == event.get(key) for key in _LABELS)
    )


def _quarantine(root: Path, report_id: str, data: bytes, reason: str, now: datetime) -> None:
    folder = _directory(root, "quarantine")
    target = folder / f"{now.date().isoformat()}_{report_id}.invalid.json"
    for path, content in ((target, data), (target.with_suffix(".reason.txt"), reason.encode("utf-8"))):
        info = _existing(path)
        if info is None:
            _publish(path, content, now)
        elif _read(path, info, _MAX_QUARANTINE) != content:
            raise ValueError(f"В карантине уже есть другой файл {path.name}")


def _acknowledge(source: Path, info: os.stat_result) -> None:
    from rem_card.services.storage_maintenance import remove_unchanged

    if not remove_unchanged(source, info):
        raise OSError("Входящий файл открыт или изменился")


def process_locked(
    root: Path, *, now: datetime, allowed: dict[str, tuple[int, int, int, int]] | None = None,
    cancelled: Callable[[], bool] = lambda: False,
) -> dict:
    from rem_card.services.storage_maintenance import read_exclusive, renew_archive

    result = {"processed": 0, "invalid": 0, "skipped": 0, "errors": [], "summary_path": "",
              "index_warnings": {}, "blocked_inputs": 0}
    pending = defaultdict(list)
    try:
        _check_path(root, directory=True)
        crash = _directory(root, *CRASH_SUBDIR_PARTS)
        incoming = _directory(crash, "incoming")
        summaries = _directory(crash, "summaries")
        sources = []
        names = allowed if allowed is not None else (source.name for source in incoming.iterdir())
        for name in names:
            if not is_incoming(name):
                result["skipped"] += 1
                continue
            sources.append(incoming / name)
        if not sources:
            return result
        months, known, blocked = _load_indexes(summaries)
        result["index_warnings"] = blocked
    except (OSError, ValueError, RecursionError) as exc:
        result["errors"].append(f"Чтение диагностики: {exc}")
        return result

    for source in sorted(sources):
        if cancelled():
            result["errors"].append("Обработка прервана")
            return result
        report_id = _INCOMING.fullmatch(source.name)[2]
        try:
            info = _check_path(source)
            if allowed is not None and allowed[source.name] != (
                info.st_size, info.st_mtime_ns, info.st_dev, info.st_ino
            ):
                raise OSError("Входящий файл изменился после проверки")
            # Bound even the quarantine copy. Larger, unrecognized inputs are
            # left untouched and explicitly reported, never read into memory.
            data = read_exclusive(source, info, _MAX_QUARANTINE)
            try:
                event = _event(data, report_id)
            except ValueError as exc:
                _quarantine(crash, report_id, data, str(exc), now)
                _acknowledge(source, info)
                result["invalid"] += 1
                continue
            month = event["time"][:7].replace("-", "")
            if month in blocked:
                result["blocked_inputs"] += 1
                result["skipped"] += 1
                result["errors"].append(f"{source.name}: отчёт оставлен во входящих. Проверьте crash-summary_{month}.json")
                continue
            duplicate = report_id in known
            if duplicate and known[report_id] != (month, event["digest"]):
                raise ValueError("С этим ID уже учтено другое событие")
            folder = _directory(crash, "processed", month[:4], month[4:])
            target = folder / f"{report_id}.json"
            previous = _existing(target)
            if previous is not None:
                saved = _event(_read(target, previous, _MAX_REPORT), report_id)
                if saved["digest"] != event["digest"]:
                    raise ValueError("В архиве другой отчёт с таким ID")
                renew_archive(target, previous, now)
            else:
                _publish(target, data, now)
            months.setdefault(month, {})[report_id] = event
            known[report_id] = (month, event["digest"])
            pending[month].append((source, info, duplicate))
        except (OSError, ValueError, RecursionError) as exc:
            result["skipped"] += 1
            result["errors"].append(f"{source.name}: {exc}")

    for month, batch in sorted(pending.items()):
        if cancelled():
            result["errors"].append("Обработка прервана")
            return result
        index = summaries / f"crash-summary_{month}.json"
        summary = index.with_suffix(".md")
        try:
            if _existing(index) is None and _existing(summary) is not None:
                raise ValueError("Сводка существует без индекса")
            encoded = json.dumps(months[month], sort_keys=True, ensure_ascii=False).encode("utf-8")
            if len(encoded) > _MAX_INDEX:
                raise ValueError("Превышен размер индекса")
            _publish(index, encoded, now, replace=True)
            _publish(summary, _build_summary(month, months[month]), now, replace=True)
            result["summary_path"] = str(summary)
        except (OSError, ValueError) as exc:
            result["skipped"] += len(batch)
            result["errors"].append(f"{summary.name}: {exc}")
            continue
        for source, info, duplicate in batch:
            if cancelled():
                result["errors"].append("Обработка прервана")
                return result
            try:
                _acknowledge(source, info)
                result["skipped" if duplicate else "processed"] += 1
            except OSError as exc:
                result["skipped"] += 1
                result["errors"].append(f"{source.name}: {exc}")
    return result
