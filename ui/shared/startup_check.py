"""Keep Qt responsive while startup checks and recovery run."""
from __future__ import annotations

import json
import threading
import time
from contextvars import copy_context
from PySide6.QtCore import QEventLoop, QTimer
from rem_card.app.startup_check_worker import run_startup_probe
from rem_card.app.startup_check_worker import StartupCheckAborted


_RECOVERING_ACCESS = "Восстановление доступа к общей базе данных…"


def responsive_startup_wait(cancel, seconds):
    deadline = time.monotonic() + seconds
    loop = QEventLoop()
    timer = QTimer()
    timer.setInterval(20)
    timer.timeout.connect(lambda: loop.quit() if cancel.is_set() or time.monotonic() >= deadline else None)
    timer.start()
    try:
        while not cancel.is_set() and time.monotonic() < deadline:
            loop.exec()
    finally:
        timer.stop()
    if cancel.is_set():
        raise StartupCheckAborted()


def _run_responsive_startup_work(operation, *, update_progress=None):
    # The surrounding shell retains its admission lease and busy flag for the
    # entire nested event loop. No runtime is constructed until this returns.
    outcome = []
    finished = threading.Event()

    def run():
        try:
            outcome.append((True, operation()))
        except BaseException as exc:
            outcome.append((False, exc))
        finally:
            finished.set()
            if update_progress is None:
                QTimer.singleShot(0, loop, loop.quit)

    context = copy_context()
    thread = threading.Thread(target=lambda: context.run(run), name="RemCardStartupWorker", daemon=True)
    loop = QEventLoop()
    timer = QTimer()
    timer.setInterval(20)

    def tick():
        if update_progress is not None:
            update_progress()
        if finished.is_set():
            loop.quit()

    timer.timeout.connect(tick)
    thread.start()
    timer.start()
    try:
        while not finished.is_set():
            loop.exec()
        thread.join()
    finally:
        timer.stop()
    ok, result = outcome[0]
    if not ok:
        raise result
    return result


def responsive_startup_probe(path, cancel, *, probe=None, progress_state=None, preparing=None):
    last_progress = [None]

    def update_progress():
        value = progress_state[0] if progress_state else None
        if preparing and value and value != last_progress[0]:
            last_progress[0] = value
            stage = value.get("stage")
            total = value.get("total", 0)
            if stage == "backup" and total:
                percent = max(0, min(100, int(100 * (total - value["remaining"]) / total)))
                preparing(f"Создание копии базы: {percent}%…")
            elif stage == "writer_wait":
                preparing(_RECOVERING_ACCESS)
            elif stage in {"quick_check", "source_corruption_confirmation", "direct_check"}:
                preparing("Проверка целостности базы…")
            elif stage == "source_confirmation":
                preparing("Подтверждение состояния базы…")

    result = _run_responsive_startup_work(lambda: (probe or run_startup_probe)(path, cancel),
                                          update_progress=update_progress)
    if cancel.is_set():
        # The child may have finished between the last cancellation probe and
        # the GUI consuming its result. Do not orphan its validated candidate.
        try:
            from rem_card.app.startup_snapshot import discard
            discard(json.loads(result[1]).get("snapshot"))
        except (ValueError, TypeError, AttributeError, IndexError):
            pass
        raise StartupCheckAborted()
    return result


def role_startup_check_runner(cancel, preparing):
    """Use the same cancellable child for full scans and cheap admission reads."""
    gui_thread = threading.get_ident()

    def probe(path, mode):
        progress = [None]
        return responsive_startup_probe(path, cancel, probe=lambda path, cancel: run_startup_probe(
            path, cancel, admission_mode=mode, progress=lambda value: progress.__setitem__(0, value)),
            progress_state=progress, preparing=preparing)

    def check(path):
        preparing("Создание проверенной копии базы…")
        check.admission_receipt = None
        check.full_checked_at_epoch = None
        check.discard_snapshot()
        outcome = probe(path, "direct_admission" if check.force_full_scan else "snapshot")
        if outcome[0] and outcome[1] != "ok":
            payload = json.loads(outcome[1])
            check.admission_receipt = payload["admission"]
            check.startup_snapshot = payload["snapshot"]
            check.full_checked_at_epoch = payload.get("full_checked_at_epoch")
            check.requires_confirmation = True
            return True, "ok", False
        return outcome

    def admission_probe(path):
        preparing("Проверка доступности базы…")
        outcome = probe(path, "light")
        return json.loads(outcome[1]) if outcome[0] else None

    def check_cancelled():
        if cancel.is_set():
            raise StartupCheckAborted()

    def recover_rollback_journal(operation):
        preparing(_RECOVERING_ACCESS)
        result = _run_responsive_startup_work(operation)
        check_cancelled()
        return result

    def wait_recovery_lock(seconds):
        if cancel.wait(seconds):
            raise StartupCheckAborted()

    def wait_for_access(seconds):
        if threading.get_ident() != gui_thread:
            return wait_recovery_lock(seconds)
        check_cancelled()
        preparing(_RECOVERING_ACCESS)
        responsive_startup_wait(cancel, seconds)

    def wait_for_migration(poll):
        if threading.get_ident() != gui_thread:
            return poll(lambda: None)
        detected = threading.Event()
        shown = False

        def display():
            nonlocal shown
            if detected.is_set() and not shown and not cancel.is_set():
                shown = True
                preparing("Выполняется обновление базы данных. Вход продолжится автоматически…")

        result = _run_responsive_startup_work(lambda: poll(detected.set), update_progress=display)
        check_cancelled()
        return result

    def read_settings(operation):
        if threading.get_ident() != gui_thread:
            return operation()
        check_cancelled()
        result = _run_responsive_startup_work(operation)
        check_cancelled()
        return result

    check.read_settings = read_settings
    check.check_cancelled = check_cancelled
    check.wait_for_migration = wait_for_migration
    check.recover_rollback_journal = recover_rollback_journal
    check.wait_recovery_lock = wait_recovery_lock
    check.wait_for_access = wait_for_access
    check.recheck_under_writer = lambda path: probe(path, None)
    check.startup_snapshot = None
    check.full_checked_at_epoch = None
    check.requires_confirmation = False
    check.force_full_scan = False
    def discard_snapshot():
        from rem_card.app.startup_snapshot import discard
        discard(check.startup_snapshot)
        check.startup_snapshot = None
    check.discard_snapshot = discard_snapshot
    check.admission_probe = admission_probe
    return check
