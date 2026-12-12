"""Read legacy and segmented local logs without initializing the application."""
from __future__ import annotations

import gzip
import stat
from pathlib import Path


def log_suffix(path: Path) -> str:
    return (path.with_suffix("") if path.suffix == ".gz" else path).suffix.lower()


def open_log(path: Path):
    if path.suffix != ".gz":
        try:
            return path.open("rt", encoding="utf-8", errors="replace")
        except FileNotFoundError:
            # Maintenance may have published gzip after the directory listing.
            if "_closed." not in path.name:
                raise
            path = path.with_name(path.name + ".gz")
    return gzip.open(path, "rt", encoding="utf-8", errors="replace")


def unique_segments(paths):
    """Prefer the original during the short interval when both names exist."""
    seen = set()
    for path in paths:
        key = path.with_suffix("") if path.suffix == ".gz" else path
        if key not in seen:
            if path == key and "_closed." in key.name and not path.exists():
                path = key.with_name(key.name + ".gz")
            seen.add(key)
            yield path


def _regular_entry(path: Path) -> bool:
    try:
        info = path.lstat()
        return not stat.S_ISLNK(info.st_mode) and not getattr(info, "st_file_attributes", 0) & 0x400
    except OSError:
        return False


def metric_files(root: Path):
    for directory in (root, root / "metrics"):
        if not _regular_entry(directory) or not directory.is_dir():
            continue
        for path in unique_segments(sorted(directory.glob("metrics*.jsonl*"))):
            if _regular_entry(path) and path.is_file() and log_suffix(path) == ".jsonl":
                yield path


def report_files(root: Path):
    # Do not recurse into crash outboxes, audit or unrelated subdirectories.
    for directory in (root, root / "application", root / "diagnostics", root / "startup"):
        if not _regular_entry(directory) or not directory.is_dir():
            continue
        for path in unique_segments(sorted(directory.glob("*"))):
            if not _regular_entry(path) or not path.is_file():
                continue
            if log_suffix(path) in {".log", ".txt"}:
                yield path
