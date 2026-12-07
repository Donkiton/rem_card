"""Site-wide startup announcement and end-of-shift dismissal."""
from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import date, datetime, time
from pathlib import Path
from typing import TYPE_CHECKING

from rem_card.app.settings_db_paths import get_settings_db_path
from rem_card.app.sqlite_uri import build_sqlite_file_uri
from rem_card.app.unified_access import SessionLease
from rem_card.services.shift_service import ShiftService

if TYPE_CHECKING:
    from rem_card.services.settings.settings_service import SettingsService


ANNOUNCEMENT_SCOPE = "institution"
ANNOUNCEMENT_KEY = "startup_announcement"
MAX_TEXT_LENGTH = 600
MAX_DETAIL_LENGTH = 200


@dataclass(frozen=True)
class StartupAnnouncement:
    enabled: bool
    text: str
    detail: str
    extra: str
    start_date: date
    end_date: date | None
    revision: str = ""

    @classmethod
    def empty(cls, now: datetime | None = None) -> StartupAnnouncement:
        day = ShiftService.get_day_period(now or datetime.now())[0].date()
        return cls(False, "", "", "", day, day)

    @property
    def starts_at(self) -> datetime:
        return datetime.combine(self.start_date, time(ShiftService.SHIFT_START_HOUR))

    @property
    def ends_at(self) -> datetime | None:
        if self.end_date is None:
            return None
        last_start = datetime.combine(self.end_date, time(ShiftService.SHIFT_START_HOUR))
        return ShiftService.get_next_shift_start(last_start)

    def is_active(self, now: datetime) -> bool:
        end = self.ends_at
        return self.enabled and bool(self.text) and self.starts_at <= now and (end is None or now < end)

    def validated(self) -> StartupAnnouncement:
        if type(self.enabled) is not bool:
            raise ValueError("Некорректное состояние объявления.")
        if type(self.start_date) is not date:
            raise ValueError("Укажите допустимые даты показа объявления.")
        if self.end_date is not None:
            if type(self.end_date) is not date or self.end_date == date.max:
                raise ValueError("Укажите допустимые даты показа объявления.")
            if self.end_date < self.start_date:
                raise ValueError("Дата «По» должна совпадать с датой «С» или быть позже.")
        if not all(isinstance(value, str) for value in (self.text, self.detail, self.extra, self.revision)):
            raise ValueError("Некорректный текст объявления.")
        text, detail, extra = self.text.strip(), self.detail.strip(), self.extra.strip()
        if self.enabled and not text:
            raise ValueError("Введите основной текст объявления.")
        if len(text) > MAX_TEXT_LENGTH:
            raise ValueError(f"Основной текст должен содержать не более {MAX_TEXT_LENGTH} символов.")
        if max(len(detail), len(extra)) > MAX_DETAIL_LENGTH:
            raise ValueError(f"Каждое пояснение должно содержать не более {MAX_DETAIL_LENGTH} символов.")
        return replace(self, text=text, detail=detail, extra=extra)


@contextmanager
def _hold_settings_lease(root: str):
    if not root:
        raise ValueError("Сначала подключите общую базу RemCard.")
    lease = SessionLease(root, "startup_settings")
    if not lease.acquire():
        raise RuntimeError("Общие настройки временно недоступны.")
    try:
        yield
    finally:
        lease.release()


def read_announcement(root: str, *, now: datetime | None = None) -> StartupAnnouncement:
    """Read without initializing the settings DB or running migrations."""
    if not root:
        raise ValueError("Сначала подключите общую базу RemCard.")
    path = Path(get_settings_db_path(root))
    try:
        path.stat()
    except FileNotFoundError:
        return StartupAnnouncement.empty(now)
    with _hold_settings_lease(root), closing(
        sqlite3.connect(build_sqlite_file_uri(path, mode="ro"), uri=True, timeout=0.25)
    ) as connection:
        row = connection.execute(
            "SELECT value_json FROM app_settings WHERE scope = ? AND key = ?",
            (ANNOUNCEMENT_SCOPE, ANNOUNCEMENT_KEY),
        ).fetchone()
    if row is None:
        return StartupAnnouncement.empty(now)
    try:
        payload = json.loads(row[0])
        end_date = payload["end_date"]
        announcement = StartupAnnouncement(
            enabled=payload["enabled"],
            text=payload["text"],
            detail=payload["detail"],
            extra=payload["extra"],
            start_date=date.fromisoformat(payload["start_date"]),
            end_date=date.fromisoformat(end_date) if end_date is not None else None,
            revision=payload["revision"],
        ).validated()
        if not announcement.revision:
            raise ValueError("Пустая версия объявления.")
    except (ValueError, KeyError, TypeError) as exc:
        raise ValueError("Сохранённое объявление повреждено.") from exc
    return announcement


def save_announcement(
    root: str,
    announcement: StartupAnnouncement,
    *,
    settings_service: SettingsService | None = None,
    changed_by_role: str = "administrator",
) -> StartupAnnouncement:
    """Persist an explicit publication with a fresh dismissal identifier."""
    if not root:
        raise ValueError("Сначала подключите общую базу RemCard.")
    path = get_settings_db_path(root)
    saved = replace(announcement.validated(), revision=uuid.uuid4().hex)
    payload = {
        "enabled": saved.enabled,
        "text": saved.text,
        "detail": saved.detail,
        "extra": saved.extra,
        "start_date": saved.start_date.isoformat(),
        "end_date": saved.end_date.isoformat() if saved.end_date is not None else None,
        "revision": saved.revision,
    }

    def write(service: SettingsService) -> None:
        service.set_app_setting(
            ANNOUNCEMENT_SCOPE, ANNOUNCEMENT_KEY, payload,
            catalog_key=ANNOUNCEMENT_KEY, changed_by_role=changed_by_role,
        )

    if settings_service is not None:
        if Path(settings_service.db.db_path) != Path(path):
            raise ValueError("Для объявления требуется подключение к общей базе настроек.")
        write(settings_service)
    else:
        with _hold_settings_lease(root):
            from rem_card.services.settings.settings_service import SettingsService

            if not Path(path).is_file():
                raise ValueError("База настроек ещё не создана.")
            write(SettingsService(settings_db_path=path))
    return saved


def announcement_for_startup(
    root: str,
    suppressed_revision: str = "",
    suppressed_until: str = "",
    *,
    now: datetime | None = None,
) -> StartupAnnouncement | None:
    """Unavailable, inactive and dismissed announcements do not gate entry."""
    instant = now or datetime.now()
    try:
        announcement = read_announcement(root, now=instant)
    except (OSError, sqlite3.Error, ValueError, RuntimeError):
        return None
    if not announcement.is_active(instant):
        return None
    if is_announcement_suppressed(announcement, suppressed_revision, suppressed_until, now=instant):
        return None
    return announcement


def is_announcement_suppressed(
    announcement: StartupAnnouncement, revision: str, until: str, *, now: datetime | None = None,
) -> bool:
    if not revision or revision != announcement.revision:
        return False
    try:
        return (now or datetime.now()) < datetime.fromisoformat(until)
    except (ValueError, TypeError):
        return False


def suppress_announcement(
    announcement: StartupAnnouncement, *, now: datetime | None = None,
) -> tuple[str, str]:
    until = ShiftService.get_next_shift_start(now or datetime.now())
    return announcement.revision, until.isoformat()
