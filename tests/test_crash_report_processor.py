from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from rem_card.scripts.process_crash_reports import process_crash_reports
from rem_card.services import crash_report_processor as processor, crash_reports, storage_maintenance


def _capture_same_failure(role: str):
    try:
        raise ValueError("secret patient text")
    except ValueError:
        exc_type, exc_value, exc_traceback = sys.exc_info()
        return crash_reports.capture_exception(
            "unhandled_python_exception",
            exc_type,
            exc_value,
            exc_traceback,
            role=role,
        )


def test_processor_groups_reports_quarantines_invalid_and_applies_retention(tmp_path, monkeypatch):
    spool = tmp_path / "spool"
    data_root = tmp_path / "Custom RemCard Root"
    monkeypatch.setenv("REMCARD_CRASH_OUTBOX_DIR", str(spool))
    _capture_same_failure("doctor")
    _capture_same_failure("nurse")
    assert crash_reports.flush_local_crash_outbox(data_root)["delivered"] == 2

    root = data_root / "logs" / "diagnostics" / "crashes"
    (root / "incoming" / "broken.json").write_text("not-json", encoding="utf-8")
    (root / "incoming" / ("b" * 32 + ".json")).write_text("not-json", encoding="utf-8")
    old_processed = root / "processed" / "2020" / "01" / "old.json"
    old_processed.parent.mkdir(parents=True, exist_ok=True)
    old_known = old_processed.with_name("c" * 32 + ".json")
    old_time = (datetime.now() - timedelta(days=181)).timestamp()
    for path in (old_processed, old_known):
        path.write_text("{}", encoding="utf-8")
        os.utime(path, (old_time, old_time))

    result = process_crash_reports(data_root, retention_days=180)

    assert result["processed"] == 2
    assert result["invalid"] == 1
    assert result["removed_older_than_days"] >= 1
    assert not old_known.exists()
    assert old_processed.is_file()
    summary = Path(result["summary_path"]).read_text(encoding="utf-8")
    assert "Обработано событий: 2" in summary
    assert "Повторений: 2" in summary
    assert "doctor" in summary and "nurse" in summary
    assert "secret patient text" not in summary
    invalid, = (root / "quarantine").glob("*_" + "b" * 32 + ".invalid.json")
    assert invalid.read_text() == "not-json"
    assert invalid.with_suffix(".reason.txt").is_file()
    assert list((root / "incoming").glob("*.json")) == [root / "incoming" / "broken.json"]


NOW = datetime(2026, 12, 18, 12)


@pytest.fixture
def paths(tmp_path):
    return crash_reports.ensure_shared_crash_directories(tmp_path)


def _report(paths, digit="1", *, suffix="", **fields):
    report_id = digit * 32
    payload = {
        "id": report_id, "schema_version": 1, "event_type": "ui_hang",
        "fingerprint": "abc", "occurred_at": "2026-07-31T23:59:59+10:00",
        "app_version": "5.2.4", "role": "doctor", "host": "PC1",
        "frames": [{"file": "C:/private/path/sample.py", "line": 10, "function": "run"}],
        "details": {"native_trace": ["private text"]}, **fields,
    }
    source = paths["incoming"] / f"{report_id}.json{suffix}"
    source.write_text(json.dumps(payload), encoding="utf-8")
    return source


def _preview(source):
    info = source.lstat()
    return {source.name: (info.st_size, info.st_mtime_ns, info.st_dev, info.st_ino)}


def test_corrupt_old_index_does_not_block_another_month(tmp_path, paths):
    damaged = paths["summaries"] / "crash-summary_202601.json"
    damaged.write_bytes(b"{")
    summary = damaged.with_suffix(".md")
    summary.write_bytes(b"keep January")
    archive = paths["processed"] / "2026" / "01" / ("a" * 32 + ".json")
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b"keep original")
    for path in (damaged, summary, archive):
        os.utime(path, (1_000_000_000, 1_000_000_000))
    for day in range(2):
        report = _report(paths, str(day + 1), occurred_at="2026-12-10T09:00:00")
        result = process_crash_reports(tmp_path, now=NOW + timedelta(days=day))
        assert result["processed"] == 1 and not result["errors"]
        assert damaged.name in result["index_warnings"]["202601"]
        assert not report.exists()
    process_crash_reports(tmp_path, now=NOW + timedelta(days=2))
    assert damaged.read_bytes() == b"{" and summary.read_bytes() == b"keep January"
    assert archive.read_bytes() == b"keep original"
    december = paths["summaries"] / "crash-summary_202612.json"
    assert len(json.loads(december.read_bytes())) == 2


@pytest.mark.parametrize("damage", ["json", "entry", "read", "duplicate"])
def test_bad_month_waits_for_repair_while_valid_month_proceeds(tmp_path, paths, monkeypatch, damage):
    _report(paths)
    assert process_crash_reports(tmp_path, now=NOW)["processed"] == 1
    index = paths["summaries"] / "crash-summary_202607.json"
    original = index.read_bytes()
    summary = index.with_suffix(".md").read_bytes()
    waiting = _report(paths, "2", suffix=".processing.456")
    healthy = _report(paths, "3", occurred_at="2026-08-03T00:00:00")
    with monkeypatch.context() as patch:
        if damage == "json":
            index.write_bytes(b"{")
        elif damage == "duplicate":
            index.write_bytes(original[:-1] + b"," + original[1:])
        elif damage == "entry":
            # A malformed index must not seed the valid month with partial IDs.
            event = next(iter(json.loads(original).values()))
            index.write_text(json.dumps({healthy.stem: event, "bad": {}}))
        else:
            read = processor._read

            def unavailable(path, *args):
                if path == index:
                    raise PermissionError("busy")
                return read(path, *args)

            patch.setattr(processor, "_read", unavailable)
        damaged = index.read_bytes()
        expired = paths["summaries"] / "crash-summary_20250101_050000.md"
        expired.write_text("expired", encoding="utf-8")
        os.utime(expired, (1_000_000_000, 1_000_000_000))
        result = process_crash_reports(tmp_path, now=NOW + timedelta(days=1))
        assert not expired.exists()
        assert result["processed"] == result["skipped"] == 1 and result["errors"]
        assert waiting.exists() and not healthy.exists()
        assert index.read_bytes() == damaged and index.with_suffix(".md").read_bytes() == summary
    index.write_bytes(original)
    _report(paths, "3", occurred_at="2026-08-03T00:00:00", sent_at="2026-12-20")
    retry = process_crash_reports(tmp_path, now=NOW + timedelta(days=2))
    assert not retry["errors"] and retry["processed"] == retry["skipped"] == 1
    assert not waiting.exists() and len(json.loads(index.read_bytes())) == 2
    assert len(json.loads((paths["summaries"] / "crash-summary_202608.json").read_bytes())) == 1


def test_monthly_index_survives_retries_and_archive_retention(tmp_path, paths):
    source = _report(paths, suffix=".processing.456")
    raw = source.read_bytes()
    stale = (NOW - timedelta(days=140)).timestamp()
    os.utime(source, (stale, stale))
    next_month = _report(paths, "2", occurred_at="2026-08-01T00:01:00+10:00")
    result = processor.process_locked(tmp_path, now=NOW, allowed=_preview(source))
    assert not result["errors"] and result["processed"] == 1
    assert not source.exists() and next_month.is_file()
    archived = paths["processed"] / "2026" / "07" / ("1" * 32 + ".json")
    assert archived.read_bytes() == raw
    assert archived.stat().st_mtime == NOW.timestamp()
    july = paths["summaries"] / "crash-summary_202607.md"
    assert Path(result["summary_path"]) == july
    _report(paths, sent_at="2026-12-19T12:00:00+10:00")
    _report(paths, "3", role="nurse", host="PC2", app_version="5.2.5")
    result = processor.process_locked(tmp_path, now=NOW + timedelta(days=1))
    assert not result["errors"] and result["processed"] == 2 and result["skipped"] == 1
    assert archived.read_bytes() == raw
    summary = july.read_text(encoding="utf-8")
    assert "Повторений: 2" in summary and "private" not in summary
    assert "sample.py:10 run" in summary
    assert "| 5.2.4 | doctor | PC1 | 1 |" in summary
    assert "| 5.2.5 | nurse | PC2 | 1 |" in summary
    assert "Повторений: 1" in (paths["summaries"] / "crash-summary_202608.md").read_text(encoding="utf-8")
    archived.unlink()  # Simulate the shorter retention of originals.
    _report(paths, "4")
    result = processor.process_locked(tmp_path, now=NOW + timedelta(days=100))
    assert not result["errors"] and result["processed"] == 1
    assert "Повторений: 3" in july.read_text(encoding="utf-8")


@pytest.mark.parametrize("suffix", [".json", ".md"])
def test_interrupted_publication_recovers_once(tmp_path, paths, monkeypatch, suffix):
    source = _report(paths)
    original = processor._publish

    def interrupt(path, *args, **kwargs):
        if path.parent == paths["summaries"] and path.suffix == suffix:
            raise OSError("network interrupted")
        return original(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(processor, "_publish", interrupt)
        failed = processor.process_locked(tmp_path, now=NOW)
    assert failed["errors"] and source.exists()
    recovered = processor.process_locked(tmp_path, now=NOW)
    assert not recovered["errors"] and not source.exists()
    summary = Path(recovered["summary_path"])
    assert "Повторений: 1" in summary.read_text(encoding="utf-8")
    assert processor.process_locked(tmp_path, now=NOW)["processed"] == 0
    assert len(list(paths["processed"].rglob("*.json"))) == 1


def test_conflicting_redelivery_never_overwrites_original(tmp_path, paths):
    source = _report(paths)
    raw = source.read_bytes()
    assert processor.process_locked(tmp_path, now=NOW)["processed"] == 1
    _report(paths, host="OTHER")
    result = processor.process_locked(tmp_path, now=NOW)
    assert result["errors"] and source.is_file()
    archived, = paths["processed"].rglob("*.json")
    assert archived.read_bytes() == raw
    summary, = paths["summaries"].glob("*.md")
    assert "OTHER" not in summary.read_text(encoding="utf-8")


def test_io_error_is_not_an_invalid_report(tmp_path, paths, monkeypatch):
    source = _report(paths)

    def disconnected(*args, **kwargs):
        raise OSError("network disconnected")

    monkeypatch.setattr(storage_maintenance, "read_exclusive", disconnected)
    result = processor.process_locked(tmp_path, now=NOW)
    assert result["errors"] and result["invalid"] == 0
    assert source.is_file() and not list(paths["quarantine"].iterdir())


@pytest.mark.skipif(os.name != "nt", reason="Windows exclusive handles")
def test_open_input_is_not_archived_or_counted(tmp_path, paths):
    source = _report(paths)
    with source.open("rb"):
        result = processor.process_locked(tmp_path, now=NOW)
    assert result["skipped"] == 1 and source.is_file()
    assert not list(paths["processed"].iterdir()) and not list(paths["summaries"].iterdir())
    assert processor.process_locked(tmp_path, now=NOW)["processed"] == 1


def test_changed_input_is_preserved_before_acknowledgement(tmp_path, paths, monkeypatch):
    source = _report(paths)
    original = processor._build_summary

    def replace_incoming(*args):
        source.write_bytes(b"changed")
        return original(*args)

    monkeypatch.setattr(processor, "_build_summary", replace_incoming)
    result = processor.process_locked(tmp_path, now=NOW)
    assert result["errors"] and source.read_bytes() == b"changed"


def test_only_plain_known_names_are_processed(tmp_path, paths):
    source = _report(paths)
    hard_link = tmp_path / "outside.json"
    os.link(source, hard_link)
    unknown = _report(paths, "2", suffix=".tmp")
    bad_date = paths["incoming"] / ("2026-02-31_" + "3" * 32 + ".json")
    bad_date.write_bytes(b"unknown")
    result = processor.process_locked(tmp_path, now=NOW)
    assert result["errors"] and result["processed"] == result["invalid"] == 0
    assert source.exists() and unknown.exists() and bad_date.exists()
    assert not list(paths["processed"].rglob("*.json"))


def test_changed_after_preview_is_not_processed(tmp_path, paths):
    source = _report(paths)
    allowed = _preview(source)
    source.write_bytes(b"replaced")
    result = processor.process_locked(tmp_path, now=NOW, allowed=allowed)
    assert result["errors"] and source.read_bytes() == b"replaced"
    assert not list(paths["quarantine"].iterdir())


def test_oversized_and_tampered_reports_are_handled_conservatively(tmp_path, paths):
    source = _report(paths, id="../invalid")
    oversize = _report(paths, "2")
    oversize.write_bytes(b"x" * (processor._MAX_REPORT + 1))
    enormous = _report(paths, "3")
    enormous.write_bytes(b"x" * (processor._MAX_QUARANTINE + 1))
    result = processor.process_locked(tmp_path, now=NOW)
    assert result["errors"] and result["invalid"] == 2 and result["processed"] == 0
    assert not source.exists() and not oversize.exists() and enormous.is_file()
    assert len(list(paths["quarantine"].glob("*.invalid.json"))) == 2
    assert not list(paths["processed"].iterdir())
