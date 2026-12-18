from __future__ import annotations

import json
import sys
import threading
import time
from datetime import datetime
from pathlib import Path


PROJECT_DIR = Path(__file__).resolve().parents[1]
PACKAGE_PARENT = PROJECT_DIR.parent
if str(PACKAGE_PARENT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_PARENT))

from rem_card.app import jsonl_audit_log  # noqa: E402


def test_audit_is_written_locally_before_shared_mirror(tmp_path, monkeypatch):
    assert jsonl_audit_log.flush_audit_mirror(timeout_sec=1.0)
    local_logs = tmp_path / "program" / "logs"
    shared_root = tmp_path / "database"
    shared_started = threading.Event()
    release_shared = threading.Event()
    original_append = jsonl_audit_log._append_jsonl

    monkeypatch.setattr(
        jsonl_audit_log,
        "get_writable_runtime_logs_dir",
        lambda: str(local_logs),
    )

    def delayed_shared_append(path, payload, **kwargs):
        if Path(path).is_relative_to(shared_root):
            shared_started.set()
            release_shared.wait(timeout=2.0)
        return original_append(path, payload, **kwargs)

    monkeypatch.setattr(jsonl_audit_log, "_append_jsonl", delayed_shared_append)

    started_at = time.monotonic()
    jsonl_audit_log.write_audit_event(
        "startup_test",
        baza_dir=str(shared_root),
        role="doctor",
        details={"phase": "test"},
    )
    elapsed = time.monotonic() - started_at

    local_files = list(local_logs.glob("audit/audit_*.jsonl"))
    assert elapsed < 0.25
    assert len(local_files) == 1
    local_payload = json.loads(local_files[0].read_text(encoding="utf-8").strip())
    assert local_payload["event"] == "startup_test"
    assert local_payload["phase"] == "test"
    assert shared_started.wait(timeout=1.0)

    release_shared.set()
    assert jsonl_audit_log.flush_audit_mirror(timeout_sec=1.0)
    date = datetime.fromisoformat(local_payload["ts"])
    folder = shared_root / "logs" / "audit" / f"{date:%Y}" / f"{date:%m}"
    shared_files = list(folder.glob(f"audit_{date:%Y%m%d}_*_closed.jsonl"))
    assert len(shared_files) == 1
    assert json.loads(shared_files[0].read_text(encoding="utf-8")) == local_payload
    assert not list(shared_root.rglob("*_active.jsonl"))


def test_local_audit_does_not_touch_database_when_root_is_not_supplied(tmp_path, monkeypatch):
    local_logs = tmp_path / "program" / "logs"
    monkeypatch.setattr(
        jsonl_audit_log,
        "get_writable_runtime_logs_dir",
        lambda: str(local_logs),
    )
    monkeypatch.setattr(
        jsonl_audit_log,
        "_enqueue_audit_mirror",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("shared mirror must not be used")
        ),
    )

    jsonl_audit_log.write_audit_event("local_only")

    assert len(list(local_logs.glob("audit/audit_*.jsonl"))) == 1


def test_shared_burst_keeps_event_month_and_root_across_new_year(tmp_path, monkeypatch):
    class Clock:
        now = staticmethod(iter([
            datetime(2026, 12, 31, 23, 59, 59),
            datetime(2026, 12, 31, 23, 59, 59),
            datetime(2027, 1, 1),
            datetime(2027, 1, 1),
        ]).__next__)

    monkeypatch.setattr(jsonl_audit_log, "datetime", Clock)
    monkeypatch.setattr(jsonl_audit_log, "get_writable_runtime_logs_dir", lambda: str(tmp_path / "local"))
    monkeypatch.setattr(jsonl_audit_log, "_MIRROR_BATCH_SECONDS", 5)
    shared = tmp_path / "data"
    other = tmp_path / "other"
    for event, root in (("a", shared), ("b", shared), ("c", shared), ("d", other)):
        jsonl_audit_log.write_audit_event(event, baza_dir=str(root))
    assert jsonl_audit_log.flush_audit_mirror(2)
    for root, folder, day, expected in (
        (shared, "2026/12", "20261231", ["a", "b"]),
        (shared, "2027/01", "20270101", ["c"]),
        (other, "2027/01", "20270101", ["d"]),
    ):
        path, = (root / "logs" / "audit" / folder).glob(f"audit_{day}_*_closed.jsonl")
        assert [json.loads(row)["event"] for row in path.read_text(encoding="utf-8").splitlines()] == expected


def test_rename_denied_preserves_active_without_appending_again(tmp_path, monkeypatch):
    monkeypatch.setattr(jsonl_audit_log, "get_writable_runtime_logs_dir", lambda: str(tmp_path / "local"))
    shared = tmp_path / "data"
    rename = Path.rename

    def deny_shared_rename(path, target):
        if path.is_relative_to(shared):
            raise PermissionError("open by a reader")
        return rename(path, target)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", deny_shared_rename)
        jsonl_audit_log.write_audit_event("first", baza_dir=str(shared))
        assert jsonl_audit_log.flush_audit_mirror()
    jsonl_audit_log.write_audit_event("second", baza_dir=str(shared))
    assert jsonl_audit_log.flush_audit_mirror()
    active, = shared.rglob("*_active.jsonl")
    closed, = shared.rglob("*_closed.jsonl")
    assert json.loads(active.read_text(encoding="utf-8"))["event"] == "first"
    assert json.loads(closed.read_text(encoding="utf-8"))["event"] == "second"


def test_disabled_storage_keeps_legacy_paths(tmp_path, monkeypatch):
    local, shared = tmp_path / "local", tmp_path / "data"
    monkeypatch.setenv("REMCARD_LOG_STORAGE_ENABLED", "0")
    monkeypatch.setattr(jsonl_audit_log, "get_writable_runtime_logs_dir", lambda: str(local))
    jsonl_audit_log.write_audit_event("legacy", baza_dir=str(shared))
    assert jsonl_audit_log.flush_audit_mirror()
    for directory in (local, shared / "logs"):
        path, = directory.glob("audit_????????.jsonl")
        assert json.loads(path.read_text(encoding="utf-8"))["event"] == "legacy"
