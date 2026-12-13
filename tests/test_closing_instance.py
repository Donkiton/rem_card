from __future__ import annotations

from contextlib import closing
import ctypes
from ctypes import wintypes
import json
import os
import socket
import sqlite3
import subprocess
import sys
import textwrap
import time
import uuid
from types import SimpleNamespace

import pytest

from rem_card.app import closing_instance


@pytest.mark.skipif(os.name != "nt", reason="Windows process handles and jobs")
@pytest.mark.parametrize("hot_journal", [False, True])
def test_force_button_releases_shared_writer_for_another_workstation(tmp_path, monkeypatch, hot_journal, request):
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QApplication, QPushButton
    from rem_card.app import startup_db_guard
    from rem_card.app.sqlite_shared import SQLiteWriteController, db_writer_busy

    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])
    archive = tmp_path / "archiv"
    archive.mkdir()
    path = archive / "db.lock"
    database = archive / "rao_journal.db"
    with closing(sqlite3.connect(database, isolation_level=None)) as conn:
        conn.execute("CREATE TABLE records (value BLOB)")
        conn.execute("INSERT INTO records VALUES ('confirmed')")
    script = textwrap.dedent("""
        import sqlite3, sys, time
        from pathlib import Path
        from rem_card.app.closing_instance import ClosingInstance
        from rem_card.app.sqlite_shared import FileWriteLock
        root = Path(sys.argv[1])
        instance = ClosingInstance(root, "force-writer")
        lock = FileWriteLock(str(root / "archiv" / "db.lock"))
        assert lock.acquire("doctor", "force-test")
        if sys.argv[2] == "hot":
            db = sqlite3.connect(root / "archiv" / "rao_journal.db")
            db.execute("PRAGMA cache_size=2")
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE records SET value='uncommitted'")
            db.executemany("INSERT INTO records VALUES (zeroblob(4000))", [()] * 24)
        assert instance.publish(time.monotonic())
        print("ready", flush=True)
        time.sleep(20)
    """)
    monkeypatch.setattr(closing_instance, "MANUAL_CLOSE_DELAY_SEC", 0)
    monkeypatch.setattr(socket, "gethostname", lambda: "second-workstation")
    monkeypatch.setattr(startup_db_guard, "resolve_baza_dir", lambda: str(tmp_path))
    monkeypatch.setattr(startup_db_guard, "_load_or_create_client_policy", lambda *_: None)
    controller = SQLiteWriteController(str(database), str(path), "nurse")
    nurse = sqlite3.connect(database, isolation_level=None)
    request.addfinalizer(nurse.close)
    assert nurse.execute("SELECT COUNT(*) FROM records").fetchone() == (1,)
    args = [sys.executable, "-c", script, str(tmp_path), "hot" if hot_journal else "idle"]
    with subprocess.Popen(args, stdout=subprocess.PIPE, text=True) as previous:
        try:
            assert previous.stdout.readline().strip() == "ready"
            original = path.stat()
            assert db_writer_busy(path)
            assert not controller.lock.acquire("nurse", "blocked")
            target = closing_instance.ClosingObservation.open(tmp_path, "force-writer")
            assert target and target.force_available

            def click_force():
                buttons = app.activeModalWidget().findChildren(QPushButton)
                next(button for button in buttons if button.text() == "Принудительно закрыть").click()

            QTimer.singleShot(0, click_force)
            closing_instance.show_closing_dialog(target)
            assert previous.wait(timeout=5) == 2
        finally:
            if previous.poll() is None:
                previous.kill()

    assert not db_writer_busy(path)
    assert (archive / "rao_journal.db-journal").exists() == hot_journal
    # An already open role can write before anybody signs back in.
    with controller.transaction(nurse, source="nurse_mark") as cursor:
        cursor.execute("INSERT INTO records VALUES ('nurse')")
    assert nurse.execute("SELECT value FROM records").fetchall() == [("confirmed",), ("nurse",)]
    assert nurse.execute("PRAGMA quick_check").fetchone() == ("ok",)
    assert startup_db_guard.run_startup_db_guard(role="nurse").ok
    assert not (archive / "rao_journal.db-journal").exists()
    assert os.path.samestat(original, path.stat())
    assert not db_writer_busy(path)


def _hold_marker_exclusively(api, path):
    create_file = api.CreateFileW
    create_file.restype = wintypes.HANDLE
    create_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    handle = create_file(str(path), 0x80000000, 0, None, 3, 0, None)
    assert handle and handle != ctypes.c_void_p(-1).value
    return handle


@pytest.mark.skipif(os.name != "nt", reason="Windows process handles and jobs")
def test_observer_waits_and_terminates_only_the_verified_previous_job(tmp_path, monkeypatch):
    # Subtracting this start time from its rounded deadline loses precision.
    started = 1001.1
    clock = SimpleNamespace(monotonic=lambda: started + 119.9)
    monkeypatch.setattr(closing_instance, "time", clock)
    script = textwrap.dedent("""
        import subprocess
        import sys
        import time
        from rem_card.app.closing_instance import ClosingInstance

        instance = ClosingInstance(sys.argv[1], "test-session")
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        assert instance.publish(float(sys.argv[2]))
        print(child.pid, flush=True)
        time.sleep(60)
    """)
    previous = subprocess.Popen([sys.executable, "-c", script, str(tmp_path), str(started)],
                                stdout=subprocess.PIPE, text=True)
    unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    api = closing_instance._process_api()
    child_handle = None
    target = None
    try:
        child_pid = int(previous.stdout.readline())
        child_handle = api.OpenProcess(closing_instance._SYNCHRONIZE, False, child_pid)
        assert child_handle
        path = closing_instance._marker_path(tmp_path, "test-session")
        published = path.read_text(encoding="utf-8")
        stale = json.loads(published)
        stale["created"] -= 1
        path.write_text(json.dumps(stale), encoding="utf-8")
        assert closing_instance.ClosingObservation.open(tmp_path, "test-session") is None
        path.write_text(published, encoding="utf-8")

        target = closing_instance.ClosingObservation.open(tmp_path, "test-session")
        assert target is not None and target.active
        assert closing_instance.MANUAL_CLOSE_DELAY_SEC == 120.0
        assert not target.force_available and not target.force()
        clock.monotonic = lambda: started + 120.0
        handle = _hold_marker_exclusively(api, path)
        try:
            assert target.active
            assert not target.force_available and not target.force()
        finally:
            api.CloseHandle(handle)
        assert target.force_available
        concurrent = {**json.loads(published), "attempt": uuid.uuid4().hex}
        path.write_text(json.dumps(concurrent), encoding="utf-8")
        assert not target.active and not target.force()
        assert previous.poll() is None
        path.write_text(published, encoding="utf-8")
        assert target.force_available and target.force()
        assert previous.wait(timeout=5) == 2
        assert api.WaitForSingleObject(child_handle, 5000) == 0
        assert not target.active
        assert unrelated.poll() is None
    finally:
        if target is not None:
            target.close()
        if previous.poll() is None:
            previous.kill()
        previous.wait(timeout=5)
        if child_handle:
            if api.WaitForSingleObject(child_handle, 0) == closing_instance._WAIT_TIMEOUT:
                try:
                    os.kill(child_pid, 15)
                except PermissionError:
                    assert api.WaitForSingleObject(child_handle, 1000) == 0
            api.CloseHandle(child_handle)
        if unrelated.poll() is None:
            unrelated.kill()
        unrelated.wait(timeout=5)


@pytest.mark.skipif(os.name != "nt", reason="Windows marker sharing")
def test_observer_finds_a_new_attempt_while_the_old_marker_is_open(tmp_path, monkeypatch):
    script = textwrap.dedent("""
        import sys
        import time
        from rem_card.app.closing_instance import ClosingInstance

        instance = ClosingInstance(sys.argv[1], 'some-shutdown')
        assert instance.publish(time.monotonic())
        print('published', flush=True)
        sys.stdin.readline()
        instance.cancel()
        print('cancelled', flush=True)
        sys.stdin.readline()
    """)
    marker = closing_instance._marker_path(tmp_path, "some-shutdown")
    marker.write_bytes(b"")
    target = None
    with marker.open("rb"):
        previous = subprocess.Popen([sys.executable, "-c", script, str(tmp_path)],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        try:
            assert previous.stdout.readline().strip() == "published"
            target = closing_instance.ClosingObservation.open(tmp_path, "some-shutdown")
            assert target is not None and target.active
            monkeypatch.setattr(closing_instance, "MANUAL_CLOSE_DELAY_SEC", 0)
            assert target.force_available
            locked = _hold_marker_exclusively(target.api, marker.with_suffix(".pending.json"))
            try:
                previous.stdin.write("cancel\n")
                previous.stdin.flush()
                assert previous.stdout.readline().strip() == "cancelled"
                assert not target.active and not target.force()
            finally:
                target.api.CloseHandle(locked)
            assert not target.active
            assert closing_instance.ClosingObservation.open(tmp_path, "some-shutdown") is None
            assert previous.poll() is None
        finally:
            if target is not None:
                target.close()
            if previous.poll() is None:
                previous.kill()
            previous.wait(timeout=5)


@pytest.mark.skipif(os.name != "nt", reason="Windows process handles and jobs")
@pytest.mark.parametrize("force_race", [True, False])
def test_exit_cleans_up_workers_and_preserves_deliberate_handoff(tmp_path, monkeypatch, force_race):
    script = textwrap.dedent("""
        import os
        import subprocess
        import sys
        import time
        from rem_card.app.closing_instance import ClosingInstance
        from rem_card.app.process_launch import popen_hidden

        instance = ClosingInstance(sys.argv[1], 'some-shutdown')
        assert instance.job
        command = [sys._base_executable, '-c', 'import time; time.sleep(20)']
        worker = subprocess.Popen(command)
        handoff = popen_hidden(command, breakaway=True)
        assert instance.publish(time.monotonic())
        print(worker.pid, handoff.pid, flush=True)
        if sys.stdin.readline() == 'crash\\n':
            os._exit(7)
    """)
    previous = subprocess.Popen([sys.executable, "-c", script, str(tmp_path)],
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    api = closing_instance._process_api()
    target = None
    children = {}

    def finish_root(*, crash=False):
        previous.stdin.write("crash\n" if crash else "exit normally\n")
        previous.stdin.flush()
        assert previous.wait(timeout=5) == (7 if crash else 0)

    try:
        worker_pid, handoff_pid = map(int, previous.stdout.readline().split())
        for pid in (worker_pid, handoff_pid):
            children[pid] = api.OpenProcess(closing_instance._SYNCHRONIZE, False, pid)
            assert children[pid]
        if not force_race:
            finish_root(crash=True)
            previous._handle.Close()
        monkeypatch.setattr(closing_instance, "MANUAL_CLOSE_DELAY_SEC", 0)
        target = closing_instance.ClosingObservation.open(tmp_path, "some-shutdown")
        if force_race:
            assert target is not None and target.active
            terminate_job = target.api.TerminateJobObject

            def terminate_after_normal_exit(job, code):
                # Reproduce the race between the last check and the OS call.
                finish_root()
                return terminate_job(job, code)

            monkeypatch.setattr(target.api, "TerminateJobObject", terminate_after_normal_exit)
            assert target.force()
        else:
            assert target is None
        assert api.WaitForSingleObject(children[worker_pid], 5000) == 0
        assert api.WaitForSingleObject(children[handoff_pid], 0) == closing_instance._WAIT_TIMEOUT
        assert target is None or not target.active
    finally:
        if target is not None:
            target.close()
        if previous.poll() is None:
            previous.kill()
        previous.wait(timeout=5)
        for pid, handle in children.items():
            if handle:
                if api.WaitForSingleObject(handle, 0) == closing_instance._WAIT_TIMEOUT:
                    try:
                        os.kill(pid, 15)
                    except PermissionError:
                        assert api.WaitForSingleObject(handle, 1000) == 0
                api.CloseHandle(handle)


@pytest.mark.skipif(os.name != "nt", reason="Windows process handles and jobs")
def test_observer_can_force_a_retained_job_when_the_root_handle_is_gone(tmp_path, monkeypatch):
    # Keep a named job in a separate observer after the previous root exited.
    # The worker is real and still running in that job.
    api = closing_instance._process_api()
    with subprocess.Popen([sys._base_executable, "-c", "pass"]) as root:
        state = {"pid": root.pid, "created": closing_instance._creation_time(api, int(root._handle)),
                 "instance": uuid.uuid4().hex, "started": time.monotonic(), "attempt": uuid.uuid4().hex}
    assert state["created"]
    job = api.CreateJobObjectW(None, closing_instance._job_name(state))
    assert job
    gate = api.CreateEventW(None, True, False, closing_instance._cancel_event_name(state))
    assert gate
    target = None
    worker = subprocess.Popen([sys._base_executable, "-c", "import time; time.sleep(20)"])
    try:
        assert api.AssignProcessToJobObject(job, int(worker._handle))
        path = closing_instance._marker_path(tmp_path, "orphan")
        path.write_text(json.dumps(state), encoding="utf-8")
        # A late launch may no longer be able to open the process object.
        monkeypatch.setattr(api, "OpenProcess", lambda *_: None)
        monkeypatch.setattr(closing_instance, "_process_api", lambda: api)
        monkeypatch.setattr(closing_instance, "MANUAL_CLOSE_DELAY_SEC", 0)
        target = closing_instance.ClosingObservation.open(tmp_path, "orphan")
        assert target is not None and target.process is None and target.active
        assert target.force()
        assert worker.wait(timeout=5) == 2
        assert not target.active
    finally:
        if target is not None:
            target.close()
        if worker.poll() is None:
            worker.kill()
        worker.wait(timeout=5)
        api.CloseHandle(job)
        api.CloseHandle(gate)


def test_dialog_cannot_be_dismissed_before_completion_and_enables_manual_force():
    from PySide6.QtCore import QEvent, Qt, QTimer
    from PySide6.QtGui import QKeyEvent
    from PySide6.QtWidgets import QApplication, QPushButton

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    app = QApplication.instance() or QApplication([])

    class Target:
        active = True
        force_available = False
        forced = False
        closed = False

        def force(self):
            self.forced = True
            self.active = False
            return True

        def close(self):
            self.closed = True

    target = Target()
    result = []

    def try_close():
        dialog = app.activeModalWidget()
        force = next(button for button in dialog.findChildren(QPushButton) if "Принудительно" in button.text())
        minimize = next(button for button in dialog.findChildren(QPushButton) if "Свернуть" == button.text())
        result.append(not force.isEnabled())
        app.sendEvent(dialog, QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier))
        result.append(not dialog.close())
        result.append(dialog.isVisible())
        minimize.click()
        result.append(dialog.isMinimized())
        dialog.showNormal()
        target.force_available = True
        QTimer.singleShot(230, force.click)

    QTimer.singleShot(0, try_close)
    fallback = QTimer()
    fallback.setSingleShot(True)
    fallback.timeout.connect(lambda: setattr(target, "active", False))
    fallback.start(1500)
    started = time.monotonic()
    try:
        closing_instance.show_closing_dialog(target)
    finally:
        fallback.stop()
    assert result == [True, True, True, True]
    assert target.forced and target.closed
    assert time.monotonic() - started < 1.5
