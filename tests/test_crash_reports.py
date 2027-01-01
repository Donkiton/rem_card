from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest


PROJECT_DIR = Path(__file__).resolve().parents[1]
PACKAGE_PARENT = PROJECT_DIR.parent
if str(PACKAGE_PARENT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_PARENT))

from rem_card.services import crash_reports


def _same_failure():
    try:
        raise RuntimeError(r"patient secret at C:\private\patient\record.db")
    except RuntimeError:
        return sys.exc_info()


def _payloads(outbox_root: Path) -> list[dict]:
    return [json.loads(path.read_text(encoding="utf-8")) for path in sorted(outbox_root.glob("*.json"))]


def test_exception_reports_are_private_stable_and_delivered_to_arbitrary_root(tmp_path, monkeypatch):
    spool = tmp_path / "local-spool"
    data_root = tmp_path / "любое имя папки данных"
    monkeypatch.setenv("REMCARD_CRASH_OUTBOX_DIR", str(spool))

    for _ in range(2):
        exc_type, exc_value, exc_traceback = _same_failure()
        crash_reports.capture_exception(
            "unhandled_python_exception",
            exc_type,
            exc_value,
            exc_traceback,
            role="doctor",
        )

    payloads = _payloads(spool / "outbox")
    assert len(payloads) == 2
    assert payloads[0]["fingerprint"] == payloads[1]["fingerprint"]
    serialized = json.dumps(payloads, ensure_ascii=False)
    assert "patient secret" not in serialized
    assert r"C:\private" not in serialized
    assert payloads[0]["frames"][-1]["file"].endswith("test_crash_reports.py")

    delivered = crash_reports.flush_local_crash_outbox(data_root)
    assert delivered == {"delivered": 2, "failed": 0, "remaining": 0}
    incoming = data_root / "logs" / "diagnostics" / "crashes" / "incoming"
    assert len(list(incoming.glob("*.json"))) == 2
    sent = list((spool / "sent").glob("*.json"))
    assert len(sent) == 2
    assert _payloads(spool / "outbox") == []


def test_clean_session_creates_no_crash_report(tmp_path, monkeypatch):
    spool = tmp_path / "spool"
    monkeypatch.setenv("REMCARD_CRASH_OUTBOX_DIR", str(spool))
    monkeypatch.setattr(crash_reports.faulthandler, "enable", lambda **_kwargs: None)
    monkeypatch.setattr(crash_reports.faulthandler, "disable", lambda: None)

    crash_reports.initialize_crash_session(role="nurse")
    crash_reports.finalize_crash_session(exit_code=0)

    assert list((spool / "outbox").glob("*.json")) == [] if (spool / "outbox").exists() else True
    assert list((spool / "sessions").glob("*.json")) == []


@pytest.mark.parametrize(
    ("platform", "version", "compiled", "expected_handler_call"),
    [
        ("win32", (3, 11, 0), True, "disable"),
        ("win32", (3, 11, 0), False, "enable"),
        ("win32", (3, 11, 1), True, "enable"),
        ("linux", (3, 11, 0), True, "enable"),
    ],
)
def test_crash_session_bypasses_unsafe_automatic_handler(
    tmp_path, monkeypatch, platform, version, compiled, expected_handler_call
):
    monkeypatch.setenv("REMCARD_CRASH_OUTBOX_DIR", str(tmp_path / "spool"))
    monkeypatch.setattr(crash_reports, "sys", SimpleNamespace(platform=platform, version_info=version))
    monkeypatch.setattr(crash_reports, "is_compiled", lambda: compiled)
    handler_calls = []
    manual_dumps = []
    monkeypatch.setattr(crash_reports.faulthandler, "enable", lambda **kwargs: handler_calls.append("enable"))
    monkeypatch.setattr(crash_reports.faulthandler, "disable", lambda: handler_calls.append("disable"))
    monkeypatch.setattr(crash_reports.faulthandler, "dump_traceback", lambda **kwargs: manual_dumps.append(kwargs))
    monkeypatch.setattr(crash_reports, "_ui_hang_stack_signature", lambda: "synthetic")

    try:
        assert crash_reports.initialize_crash_session(role="unified")
        assert handler_calls == [expected_handler_call]
        assert crash_reports.dump_current_thread_stacks() == "captured"
        assert len(manual_dumps) == 1
    finally:
        crash_reports.finalize_crash_session(exit_code=0)


def test_ui_hang_keeps_first_dump_resume_report_and_send_times(tmp_path, monkeypatch):
    spool = tmp_path / "spool"
    data_root = tmp_path / "shared"
    monkeypatch.setenv("REMCARD_CRASH_OUTBOX_DIR", str(spool))
    monkeypatch.setattr(crash_reports.faulthandler, "enable", lambda **_kwargs: None)
    monkeypatch.setattr(crash_reports.faulthandler, "disable", lambda: None)
    monkeypatch.setattr(crash_reports.faulthandler, "dump_traceback", lambda **_kwargs: None)
    first_dump = "2026-11-01T14:31:05+10:00"
    resumed = "2026-11-01T14:31:17.235+10:00"
    reported = "2026-11-01T18:10:00+10:00"
    sent_at = "2026-11-01T18:10:30+10:00"
    now = iter(("2026-11-01T14:00:00+10:00", first_dump, "2026-11-01T16:00:00+10:00", reported, sent_at))
    monkeypatch.setattr(crash_reports, "_now_iso", lambda: next(now))

    crash_reports.initialize_crash_session(role="nurse")
    assert crash_reports.dump_current_thread_stacks() == "captured"
    crash_reports.record_ui_hang_resumed(resumed)
    assert crash_reports.dump_current_thread_stacks() == "captured"
    crash_reports.finalize_crash_session(exit_code=0)

    payload, = _payloads(spool / "outbox")
    assert payload["schema_version"] == 1
    assert payload["occurred_at"] == first_dump and payload["reported_at"] == reported
    assert payload["timestamp_source"] == "first_watchdog_dump"
    assert payload["details"]["first_dump_at"] == first_dump
    assert payload["details"]["ui_resumed_at"] == resumed and "sent_at" not in payload
    assert crash_reports.flush_local_crash_outbox(data_root)["delivered"] == 1
    incoming, = _payloads(data_root / "logs" / "diagnostics" / "crashes" / "incoming")
    local_sent, = _payloads(spool / "sent")
    assert incoming == local_sent == {**payload, "sent_at": sent_at}
    assert crash_reports.validate_crash_payload(incoming) == (True, "ok")


def test_failed_delivery_keeps_original_pending_report(tmp_path, monkeypatch):
    spool = tmp_path / "spool"
    data_root = tmp_path / "shared"
    monkeypatch.setenv("REMCARD_CRASH_OUTBOX_DIR", str(spool))
    report = crash_reports.capture_crash_event("ui_hang")
    original = report.read_bytes()
    replace = crash_reports._replace_with_retry

    def fail_shared_replace(source, target):
        if Path(target).parent.name == "incoming":
            raise PermissionError("shared destination unavailable")
        return replace(source, target)

    monkeypatch.setattr(crash_reports, "_replace_with_retry", fail_shared_replace)
    assert crash_reports.flush_local_crash_outbox(data_root) == {"delivered": 0, "failed": 1, "remaining": 1}
    assert report.read_bytes() == original
    assert _payloads(spool / "sent") == []


def test_database_failure_keeps_safe_original_codes_without_new_fingerprints(tmp_path, monkeypatch):
    from rem_card.app import db_availability, db_wait_diagnostics, role_admission

    spool = tmp_path / "spool"
    monkeypatch.setenv("REMCARD_CRASH_OUTBOX_DIR", str(spool))
    monkeypatch.setattr(crash_reports, "_DATABASE_LAST_REPORTED", {})
    monkeypatch.setattr(crash_reports, "flush_local_crash_outbox", lambda: None)
    monkeypatch.setattr(role_admission, "invalidate_role_admission", lambda: None)
    monkeypatch.setattr(db_availability, "_incident_active", False)
    monkeypatch.setattr(db_availability, "_warning_presented_for_incident", False)
    monkeypatch.setattr(db_availability, "_publish_direct_central_failure", lambda _event: True)
    monkeypatch.setattr(db_wait_diagnostics, "current_context", lambda: {
        "operation_id": "a" * 32, "session_id": "b" * 32,
    })
    os_error = PermissionError(13, "secret-parameter")
    os_error.winerror = 32
    error = sqlite3.OperationalError("attempt to write a readonly database: SELECT secret-sql")
    error.sqlite_errorcode = 776
    error.sqlite_errorname = "SQLITE_READONLY_ROLLBACK"
    error.__cause__ = os_error

    for source in ("remcard_read_one", "remcard_write:secret-clinical-label"):
        db_availability.notify_database_unavailable(
            error, context=source, database_path=r"C:\private\secret-path", failure_phase="execute",
        )

    payload, = _payloads(spool / "outbox")
    assert payload["event_type"] == "database_unavailable_runtime"
    assert payload["details"] == {
        "failure_kind": "runtime_unavailable", "phase": "runtime", "check_result": "runtime_database_unavailable",
        "error_class": "OperationalError", "sqlite_errorcode": 776, "sqlite_errorname": "SQLITE_READONLY_ROLLBACK",
        "winerror": 32, "errno": 13, "failure_source": "remcard_read_one", "failure_phase": "execute",
        "diagnostic_operation_id": "a" * 32, "diagnostic_session_id": "b" * 32,
    }
    assert "secret-" not in json.dumps(payload)


def test_stale_native_session_creates_one_native_report_without_generic_duplicate(tmp_path, monkeypatch):
    spool = tmp_path / "spool"
    monkeypatch.setenv("REMCARD_CRASH_OUTBOX_DIR", str(spool))
    monkeypatch.setattr(crash_reports, "_pid_is_running", lambda _pid: False)
    monkeypatch.setattr(crash_reports.faulthandler, "enable", lambda **_kwargs: None)
    monkeypatch.setattr(crash_reports.faulthandler, "disable", lambda: None)
    native_path = spool / "native" / "old.log"
    native_path.parent.mkdir(parents=True)
    native_path.write_text(r"Fatal Python error at C:\Users\Person\app.py", encoding="utf-8")
    marker = spool / "sessions" / "old.json"
    marker.parent.mkdir(parents=True)
    marker.write_text(
        json.dumps(
            {
                "session_id": "old-session",
                "pid": 999999,
                "role": "doctor",
                "native_path": str(native_path),
            }
        ),
        encoding="utf-8",
    )

    crash_reports.initialize_crash_session(role="doctor")
    crash_reports.finalize_crash_session(exit_code=0)

    payloads = _payloads(spool / "outbox")
    assert [payload["event_type"] for payload in payloads] == ["native_crash"]
    assert payloads[0]["details"]["previous_session_unclean"] is True
    assert r"C:\Users" not in json.dumps(payloads, ensure_ascii=False)


def test_stale_session_report_keeps_marker_subject_metadata(tmp_path, monkeypatch):
    spool = tmp_path / "spool"
    monkeypatch.setenv("REMCARD_CRASH_OUTBOX_DIR", str(spool))
    monkeypatch.setattr(crash_reports, "_pid_is_running", lambda _pid: False)
    marker = spool / "sessions" / "old.json"
    marker.parent.mkdir(parents=True)
    marker.write_text(
        json.dumps(
            {
                "session_id": "old-session",
                "pid": 4242,
                "host": "old-workstation",
                "role": "nurse",
                "app_version": "0.9.7",
                "started_at": "2026-10-01T08:00:00+10:00",
                "native_path": "",
            }
        ),
        encoding="utf-8",
    )

    crash_reports._process_stale_sessions()

    payload = _payloads(spool / "outbox")[0]
    assert payload["session_id"] == "old-session"
    assert payload["pid"] == 4242
    assert payload["host"] == "old-workstation"
    assert payload["role"] == "nurse"
    assert payload["app_version"] == "0.9.7"
    assert payload["timestamp_source"] == "detected_on_next_start"
    assert payload["subject_session_started_at"] == "2026-10-01T08:00:00+10:00"
    assert payload["reported_at"] == payload["occurred_at"]
    assert payload["reporter_pid"] == os.getpid()


def test_stale_session_keeps_marker_and_native_trace_when_report_save_fails(tmp_path, monkeypatch):
    spool = tmp_path / "spool"
    monkeypatch.setenv("REMCARD_CRASH_OUTBOX_DIR", str(spool))
    monkeypatch.setattr(crash_reports, "_pid_is_running", lambda _pid: False)
    native_path = spool / "native" / "old.log"
    native_path.parent.mkdir(parents=True)
    native_path.write_text("Fatal Python error", encoding="utf-8")
    marker = spool / "sessions" / "old.json"
    marker.parent.mkdir(parents=True)
    marker.write_text(
        json.dumps(
            {
                "session_id": "old-session",
                "pid": 4242,
                "role": "doctor",
                "app_version": "0.9.7",
                "native_path": str(native_path),
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(crash_reports, "capture_crash_event", lambda *_args, **_kwargs: None)

    crash_reports._process_stale_sessions()

    assert marker.is_file()
    assert native_path.read_text(encoding="utf-8") == "Fatal Python error"


def test_active_session_role_update_is_atomic(tmp_path, monkeypatch):
    spool = tmp_path / "spool"
    monkeypatch.setenv("REMCARD_CRASH_OUTBOX_DIR", str(spool))
    monkeypatch.setattr(crash_reports.faulthandler, "enable", lambda **_kwargs: None)
    monkeypatch.setattr(crash_reports.faulthandler, "disable", lambda: None)
    session_id = crash_reports.initialize_crash_session(role="unified")
    marker_path = spool / "sessions" / f"{session_id}.json"
    try:
        assert crash_reports.update_crash_session_role("doctor") is True
        assert json.loads(marker_path.read_text(encoding="utf-8"))["role"] == "doctor"
        assert crash_reports._CURRENT_ROLE == "doctor"
        report_path = crash_reports.capture_crash_event("previous_session_unclean")
        assert report_path is not None
        assert json.loads(report_path.read_text(encoding="utf-8"))["role"] == "doctor"

        original = marker_path.read_bytes()
        monkeypatch.setattr(
            crash_reports,
            "_atomic_write_json",
            lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("disk full")),
        )
        assert crash_reports.update_crash_session_role("nurse") is False
        assert marker_path.read_bytes() == original
        assert crash_reports._CURRENT_ROLE == "doctor"
    finally:
        crash_reports.finalize_crash_session(exit_code=0)


def test_database_outage_is_deduplicated_per_process(tmp_path, monkeypatch):
    monkeypatch.setenv("REMCARD_CRASH_OUTBOX_DIR", str(tmp_path / "spool"))
    monkeypatch.setattr(crash_reports.time, "monotonic", lambda: 15.0)
    crash_reports._DATABASE_LAST_REPORTED.clear()
    first = crash_reports.capture_database_failure(
        "network_unavailable",
        role="nurse",
        phase="runtime",
        check_result=r"unable to open Z:\secret\rao_journal.db",
    )
    second = crash_reports.capture_database_failure(
        "network_unavailable",
        role="nurse",
        phase="runtime",
        check_result=r"unable to open Z:\secret\rao_journal.db",
    )
    assert first is not None
    assert second is None
    payload = json.loads(first.read_text(encoding="utf-8"))
    assert payload["event_type"] == "database_unavailable_runtime"
    assert r"Z:\secret" not in json.dumps(payload, ensure_ascii=False)


def test_crash_atomic_write_retries_transient_windows_replace_lock(tmp_path, monkeypatch):
    monkeypatch.setenv("REMCARD_CRASH_OUTBOX_DIR", str(tmp_path / "spool"))
    original_replace = crash_reports.os.replace
    attempts = {"count": 0}

    def transient_replace(source, target):
        if attempts["count"] == 0:
            attempts["count"] += 1
            raise PermissionError("simulated antivirus lock")
        return original_replace(source, target)

    monkeypatch.setattr(crash_reports.os, "replace", transient_replace)
    path = crash_reports.capture_crash_event("previous_session_unclean")

    assert attempts["count"] == 1
    assert path is not None and path.is_file()


def test_failed_database_report_does_not_poison_deduplication(monkeypatch):
    monkeypatch.setattr(crash_reports.time, "monotonic", lambda: 15.0)
    crash_reports._DATABASE_LAST_REPORTED.clear()
    expected = Path("retry.json")
    results = iter([None, expected])
    monkeypatch.setattr(crash_reports, "capture_crash_event", lambda *_args, **_kwargs: next(results))

    assert crash_reports.capture_database_failure("network_unavailable", phase="runtime") is None
    assert crash_reports.capture_database_failure("network_unavailable", phase="runtime") == expected


def test_runtime_logs_directory_is_local_and_does_not_resolve_selected_root(tmp_path, monkeypatch):
    from rem_card.app import runtime_paths

    local_appdata = tmp_path / "local-appdata"
    program_dir = tmp_path / "program"
    monkeypatch.delenv("REMCARD_LOCAL_LOGS_DIR", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(local_appdata))
    monkeypatch.setattr(runtime_paths, "is_compiled", lambda: True)
    monkeypatch.setattr(runtime_paths, "get_executable_dir", lambda: str(program_dir))
    monkeypatch.setattr(
        runtime_paths,
        "resolve_baza_dir",
        lambda: (_ for _ in ()).throw(AssertionError("network data root must not be resolved")),
    )
    assert Path(runtime_paths.get_runtime_logs_dir()) == program_dir / "logs"


@pytest.mark.parametrize(
    ("executable_name", "argv", "expected"),
    [
        ("RemCardDoctor.exe", ["RemCardDoctor.exe"], "doctor"),
        ("RemCardNurse.exe", ["RemCardNurse.exe"], "nurse"),
        ("RemCardOperBlock.exe", ["RemCardOperBlock.exe"], "operblock"),
        (
            "RemCardOperBlockEmergency.exe",
            ["RemCardOperBlockEmergency.exe"],
            "operblock_emergency",
        ),
        (
            "RemCardOperBlockPlanned.exe",
            ["RemCardOperBlockPlanned.exe"],
            "operblock_planned",
        ),
        ("RemCardPathSetup.exe", ["RemCardPathSetup.exe"], "path_setup"),
    ],
)
def test_every_compiled_role_keeps_a_distinct_local_log_prefix(
    monkeypatch,
    executable_name,
    argv,
    expected,
):
    from rem_card.app import runtime_paths

    monkeypatch.delenv("REMCARD_LOG_PREFIX", raising=False)
    monkeypatch.setattr(runtime_paths.sys, "executable", executable_name)
    monkeypatch.setattr(runtime_paths.sys, "argv", argv)

    assert runtime_paths.get_log_file_prefix() == expected


def test_unwritable_program_logs_use_explicit_local_fallback(tmp_path, monkeypatch):
    from rem_card.app import runtime_paths

    preferred = str(tmp_path / "program" / "logs")
    fallback = str(tmp_path / "temp" / "RemCard" / "logs")
    recorded = {}
    monkeypatch.setattr(
        runtime_paths,
        "get_runtime_log_directory_candidates",
        lambda: (preferred, fallback),
    )
    monkeypatch.setattr(
        runtime_paths,
        "_runtime_log_directory_is_writable",
        lambda path: (False, "access denied") if path == preferred else (True, ""),
    )
    monkeypatch.setattr(
        runtime_paths,
        "record_runtime_log_location",
        lambda effective_dir, **kwargs: recorded.update(
            {"effective_dir": effective_dir, **kwargs}
        ),
    )
    monkeypatch.setattr(runtime_paths, "_RUNTIME_LOG_LOCATION_CACHE", None)

    assert runtime_paths.get_writable_runtime_logs_dir() == fallback
    assert recorded["effective_dir"] == fallback
    assert recorded["preferred_dir"] == preferred
    assert "access denied" in recorded["fallback_reason"]


def test_legacy_appdata_logs_are_copied_once_without_deleting_sources(tmp_path, monkeypatch):
    from rem_card.app import runtime_paths

    local_appdata = tmp_path / "local-appdata"
    target = tmp_path / "program" / "logs"
    legacy_log = local_appdata / "RemCard" / "logs" / "doctor_20260724.log"
    legacy_crash = local_appdata / "RemCard" / "crash-outbox" / "outbox" / "old.json"
    legacy_log.parent.mkdir(parents=True)
    legacy_crash.parent.mkdir(parents=True)
    legacy_log.write_text("старый лог", encoding="utf-8")
    legacy_crash.write_text('{"id": "old"}', encoding="utf-8")
    monkeypatch.setenv("LOCALAPPDATA", str(local_appdata))

    first = runtime_paths.migrate_legacy_runtime_logs(str(target))
    second = runtime_paths.migrate_legacy_runtime_logs(str(target))

    assert first["copied"] == 2
    assert first["errors"] == []
    assert second["skipped"] is True
    assert legacy_log.read_text(encoding="utf-8") == "старый лог"
    assert legacy_crash.is_file()
    assert (
        target / "migrated-appdata" / "logs" / legacy_log.name
    ).read_text(encoding="utf-8") == "старый лог"
    assert (
        target / "migrated-appdata" / "crash-outbox" / "outbox" / legacy_crash.name
    ).is_file()


def test_default_crash_spool_is_inside_active_local_logs(tmp_path, monkeypatch):
    logs_dir = tmp_path / "program" / "logs"
    monkeypatch.delenv("REMCARD_CRASH_OUTBOX_DIR", raising=False)
    monkeypatch.setattr(
        crash_reports,
        "get_writable_runtime_logs_dir",
        lambda: str(logs_dir),
    )

    assert crash_reports.get_local_crash_spool_dir() == logs_dir / "crashes"


def test_legacy_crash_outbox_is_imported_without_deleting_appdata_copy(tmp_path, monkeypatch):
    local_appdata = tmp_path / "local-appdata"
    legacy_spool = local_appdata / "RemCard" / "crash-outbox"
    active_logs = tmp_path / "program" / "logs"
    source = legacy_spool / "outbox" / "pending.json"
    source.parent.mkdir(parents=True)
    source.write_text('{"schema_version": 1, "id": "pending"}', encoding="utf-8")
    monkeypatch.delenv("REMCARD_CRASH_OUTBOX_DIR", raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(local_appdata))
    monkeypatch.setattr(crash_reports, "is_compiled", lambda: True)
    monkeypatch.setattr(
        crash_reports,
        "get_writable_runtime_logs_dir",
        lambda: str(active_logs),
    )

    result = crash_reports.migrate_legacy_crash_spool()

    assert result["outbox"] == 1
    assert result["failed"] == 0
    assert source.is_file()
    assert (active_logs / "crashes" / "outbox" / source.name).is_file()
    assert (active_logs / "crashes" / ".appdata-import-v1.json").is_file()


def test_sent_crash_retention_never_removes_pending_reports(tmp_path, monkeypatch):
    spool = tmp_path / "spool"
    monkeypatch.setenv("REMCARD_CRASH_OUTBOX_DIR", str(spool))
    sent_old = spool / "sent" / "old.json"
    sent_new = spool / "sent" / "new.json"
    pending_old = spool / "outbox" / "pending.json"
    for path in (sent_old, sent_new, pending_old):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}", encoding="utf-8")
    old_ts = time.time() - 10 * 86400
    os.utime(sent_old, (old_ts, old_ts))
    os.utime(pending_old, (old_ts, old_ts))

    removed = crash_reports.cleanup_old_local_crash_reports(retention_days=5)

    assert removed == 1
    assert not sent_old.exists()
    assert sent_new.exists()
    assert pending_old.exists()


def test_stale_marker_cannot_read_or_delete_native_path_outside_spool(tmp_path, monkeypatch):
    spool = tmp_path / "spool"
    victim = tmp_path / "patient-archive.db"
    victim.write_text("must survive", encoding="utf-8")
    monkeypatch.setenv("REMCARD_CRASH_OUTBOX_DIR", str(spool))
    monkeypatch.setattr(crash_reports, "_pid_is_running", lambda _pid: False)
    monkeypatch.setattr(crash_reports.faulthandler, "enable", lambda **_kwargs: None)
    monkeypatch.setattr(crash_reports.faulthandler, "disable", lambda: None)

    marker = spool / "sessions" / "tampered.json"
    marker.parent.mkdir(parents=True)
    marker.write_text(
        json.dumps({"session_id": "tampered", "pid": 999999, "native_path": str(victim)}),
        encoding="utf-8",
    )

    crash_reports.initialize_crash_session(role="doctor")
    crash_reports.finalize_crash_session(exit_code=0)

    assert victim.read_text(encoding="utf-8") == "must survive"
    assert not marker.exists()
    payloads = _payloads(spool / "outbox")
    assert [payload["event_type"] for payload in payloads] == ["previous_session_unclean"]


def test_recorded_exception_does_not_create_generic_shutdown_duplicate(tmp_path, monkeypatch):
    spool = tmp_path / "spool"
    monkeypatch.setenv("REMCARD_CRASH_OUTBOX_DIR", str(spool))
    monkeypatch.setattr(crash_reports.faulthandler, "enable", lambda **_kwargs: None)
    monkeypatch.setattr(crash_reports.faulthandler, "disable", lambda: None)

    crash_reports.initialize_crash_session(role="doctor")
    exc_type, exc_value, exc_traceback = _same_failure()
    recorded = crash_reports.capture_exception(
        "unhandled_python_exception",
        exc_type,
        exc_value,
        exc_traceback,
        role="doctor",
    )
    crash_reports.finalize_crash_session(exit_code=1, crash_recorded=recorded is not None)

    payloads = _payloads(spool / "outbox")
    assert [payload["event_type"] for payload in payloads] == ["unhandled_python_exception"]


def test_long_native_fault_after_watchdog_dump_keeps_safe_header_and_last_write(tmp_path, monkeypatch):
    spool = tmp_path / "spool"
    monkeypatch.setenv("REMCARD_CRASH_OUTBOX_DIR", str(spool))
    monkeypatch.setattr(crash_reports.faulthandler, "enable", lambda **_: None)
    monkeypatch.setattr(crash_reports.faulthandler, "disable", lambda: None)
    crash_reports.initialize_crash_session(role="doctor")
    path = crash_reports._CURRENT_NATIVE_PATH
    path.write_text(
        "=== REMCARD_THREAD_DUMP reason=ui_hang ts=2026-12-30T12:00:00+10:00 ===\n"
        "Windows fatal exception: access violation\n"
        + "frame\n" * 150 + "Fatal Python error: confidential message\n", encoding="utf-8",
    )
    crash_reports.finalize_crash_session(exit_code=0)
    payload, = _payloads(spool / "outbox")
    assert payload["event_type"] == "native_crash"
    from rem_card.services import crash_report_processor
    event = crash_report_processor._event(json.dumps(payload).encode(), payload["id"])
    assert event["exception_type"] == "Windows_fatal_exception_access_violation"
    assert "confidential" not in json.dumps(payload)
    assert payload["details"]["native_trace_last_write_at"]
    assert payload["timestamp_source"] != "first_watchdog_dump"
    assert len(payload["details"]["native_trace"]) <= crash_reports.MAX_NATIVE_TRACE_LINES
