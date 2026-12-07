from dataclasses import replace
from datetime import date, datetime

import pytest

from rem_card.data.settings.settings_db import SettingsDatabase
from rem_card.services.settings.startup_announcement import (
    StartupAnnouncement,
    announcement_for_startup,
    read_announcement,
    save_announcement,
    suppress_announcement,
)


def test_announcement_schedule_and_workstation_dismissal(tmp_path):
    root = str(tmp_path)
    SettingsDatabase(baza_dir=root).ensure_ready()
    before_first_shift = datetime(2026, 12, 4, 7, 59)
    first_shift = datetime(2026, 12, 4, 8)
    assert not read_announcement(root, now=first_shift).enabled

    draft = StartupAnnouncement(True, "Обновите RemCard", "После смены", "", date(2026, 12, 4), date(2026, 12, 6))
    saved = save_announcement(root, draft)
    assert read_announcement(root) == saved
    assert announcement_for_startup(root, now=before_first_shift) is None
    assert announcement_for_startup(root, now=first_shift) == saved

    at_night = datetime(2026, 12, 5, 2)
    dismissal = suppress_announcement(saved, now=at_night)
    assert dismissal == (saved.revision, "2026-12-05T08:00:00")
    assert announcement_for_startup(root, *dismissal, now=at_night) is None
    assert announcement_for_startup(root, now=at_night) == saved
    assert announcement_for_startup(root, *dismissal, now=datetime(2026, 12, 5, 8)) == saved
    assert announcement_for_startup(root, now=datetime(2026, 12, 7, 7, 59)) == saved
    assert announcement_for_startup(root, now=datetime(2026, 12, 7, 8)) is None

    updated = save_announcement(root, replace(saved, text="Доступно обновление RemCard"))
    assert announcement_for_startup(root, *dismissal, now=at_night) == updated
    save_announcement(root, replace(updated, enabled=False))
    assert announcement_for_startup(root, now=at_night) is None


def test_missing_settings_are_skipped_without_creating_data(tmp_path):
    assert announcement_for_startup(str(tmp_path)) is None
    assert not list(tmp_path.iterdir())


def test_indefinite_announcement_starts_with_selected_shift_and_can_still_be_hidden(tmp_path):
    root = str(tmp_path)
    SettingsDatabase(baza_dir=root).ensure_ready()
    first_shift = datetime(2026, 12, 4, 8)
    draft = replace(StartupAnnouncement.empty(first_shift), enabled=True, text="Объявление", end_date=None)
    saved = save_announcement(root, draft)
    assert read_announcement(root) == saved
    assert saved.ends_at is None
    assert announcement_for_startup(root, now=datetime(2026, 12, 4, 7, 59)) is None
    assert announcement_for_startup(root, now=first_shift) == saved

    later_shift = datetime(2027, 1, 25, 9)
    assert announcement_for_startup(root, now=later_shift) == saved
    dismissal = suppress_announcement(saved, now=later_shift)
    assert announcement_for_startup(root, *dismissal, now=later_shift) is None
    assert announcement_for_startup(root, *dismissal, now=datetime(2027, 1, 26, 8)) == saved


def test_invalid_announcement_is_rejected_before_publication(tmp_path):
    draft = StartupAnnouncement.empty(datetime(2026, 12, 4, 8))
    with pytest.raises(ValueError, match="основной текст"):
        save_announcement(str(tmp_path), replace(draft, enabled=True))
    with pytest.raises(ValueError, match="Дата «По»"):
        save_announcement(str(tmp_path), replace(draft, end_date=date(2026, 12, 3)))
    assert not list(tmp_path.iterdir())
