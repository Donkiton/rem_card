"""Nightly retention for PDFs generated in the shared report directory."""

from __future__ import annotations

import os
import stat
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

from rem_card.app.logger import logger
from rem_card.app.unified_access import try_exclusive_file_lock


class ReportCleanupSchedule:
    """Check local wall time and leave missed runs until another day."""

    def __init__(self, now: datetime):
        self._next_run = self._next_run_after(now)

    @staticmethod
    def _next_run_after(now: datetime) -> datetime:
        target = now.replace(hour=5, minute=0, second=0, microsecond=0)
        return target if now < target else target + timedelta(days=1)

    def take_due(self, now: datetime) -> bool:
        if now < self._next_run:
            return False
        self._next_run = self._next_run_after(now)
        return (now.hour, now.minute) == (5, 0)


def _report_creation_timestamp(path: str) -> float:
    try:
        created_at = os.path.getctime(path)
    except OSError:
        return os.path.getmtime(path)
    if os.name == "nt":
        return created_at
    # On POSIX, ctime is the inode change time.
    try:
        return min(created_at, os.path.getmtime(path))
    except OSError:
        return created_at


def _is_reparse_point(info: os.stat_result) -> bool:
    return bool(getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def cleanup_old_report_files(directory: Path, cutoff: float) -> Counter[str]:
    stats: Counter[str] = Counter()
    directory_info = directory.lstat()
    if not stat.S_ISDIR(directory_info.st_mode) or _is_reparse_point(directory_info):
        raise NotADirectoryError("Invalid report directory")

    with os.scandir(directory) as entries:
        for entry in entries:
            if not entry.name.lower().endswith(".pdf"):
                continue
            try:
                info = entry.stat(follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or _is_reparse_point(info):
                    continue
                if _report_creation_timestamp(entry.path) < cutoff:
                    os.unlink(entry.path)
                    stats["deleted"] += 1
            except FileNotFoundError:
                stats["missing"] += 1
            except PermissionError:
                stats["locked_or_denied"] += 1
            except OSError:
                stats["failed"] += 1
    return stats


def run_report_cleanup(baza_dir: str, started_at: datetime) -> None:
    root = Path(baza_dir)
    locks_dir = root / "locks"
    day = started_at.date().isoformat()
    marker = locks_dir / "report_cleanup.attempt"
    try:
        retention_days = max(1, int(os.environ.get("REMCARD_REPORT_RETENTION_DAYS", "7")))
        with try_exclusive_file_lock(locks_dir / "report_cleanup.lock") as acquired:
            if not acquired:
                return
            try:
                previous_day = marker.read_text(encoding="ascii").strip()
            except FileNotFoundError:
                previous_day = ""
            if previous_day >= day:
                return

            # Record the attempt before scanning, including attempts interrupted by a process exit.
            pending = marker.with_suffix(".tmp")
            pending.write_text(day + "\n", encoding="ascii")
            pending.replace(marker)
            cutoff = started_at.timestamp() - timedelta(days=retention_days).total_seconds()
            stats = cleanup_old_report_files(root / "report", cutoff)
            log = logger.warning if stats["locked_or_denied"] or stats["failed"] else logger.info
            log(
                "[ReportCleanup] date=%s deleted=%d missing=%d locked_or_denied=%d failed=%d",
                day, stats["deleted"], stats["missing"], stats["locked_or_denied"], stats["failed"],
            )
    except (OSError, ValueError) as exc:
        logger.warning(
            "[ReportCleanup] date=%s error=%s errno=%s winerror=%s",
            day, type(exc).__name__, getattr(exc, "errno", None), getattr(exc, "winerror", None),
        )
