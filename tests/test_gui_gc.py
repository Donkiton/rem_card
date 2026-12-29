"""Exercise real PySide ownership in isolated processes; never import a DB."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest


def run_probe(source, platform="offscreen"):
    env = dict(os.environ, QT_QPA_PLATFORM=platform, PYTHONUTF8="1")
    result = subprocess.run(
        [sys.executable, "-X", "faulthandler", "-c", textwrap.dedent(source)],
        cwd=Path(__file__).resolve().parents[1], env=env,
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=25,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("platform", ["offscreen"] + (["windows"] if os.name == "nt" else []))
def test_worker_allocations_leave_calendar_cycle_for_real_gui_timer(platform):
    run_probe("""
        import gc
        import logging
        import threading
        import time
        import weakref
        from pathlib import Path
        from rem_card.app.gui_gc import disable_automatic_gui_gc, install_gui_gc
        from PySide6.QtCore import QTimer, Qt
        from PySide6.QtWidgets import QApplication, QWidget, QDateEdit

        disable_automatic_gui_gc()
        app = QApplication([])
        records = []
        class Recorder(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())
        log = logging.Logger('probe')
        log.addHandler(Recorder())
        controller = install_gui_gc(app, logger=log)
        assert install_gui_gc(app, logger=log) is controller
        assert controller.thread() == app.thread()
        app.setQuitOnLastWindowClosed(False)
        gui_id = threading.get_native_id()
        destroyed = []
        finalized = []
        collections = []
        def observe(phase, info):
            if phase == 'start':
                collections.append(threading.get_native_id())
        gc.callbacks.append(observe)
        class Window(QWidget):
            def __del__(self):
                finalized.append(threading.get_native_id())
        root = Window()
        root.cycle = root
        date = QDateEdit(root)
        date.setCalendarPopup(True)
        date.calendarWidget()
        root.destroyed.connect(lambda: destroyed.append(threading.get_native_id()), Qt.DirectConnection)
        ref = weakref.ref(root)
        del date, root
        errors = []
        worker_ids = []
        def worker():
            try:
                time.sleep(0.05)
                worker_ids.append(threading.get_native_id())
                gc.set_threshold(10, 1, 1)
                assert not gc.isenabled()
                for _ in range(5000):
                    cycle = []
                    cycle.append(cycle)
                    tuple(Path('a/b/c').parents)
            except BaseException as exc:
                errors.append(str(exc))
        thread = threading.Thread(target=worker)
        thread.start()
        thread.join(5)
        assert not thread.is_alive() and not errors, errors
        assert ref() is not None and not destroyed and not collections
        # Exercise the production timer/event loop, not just a direct method.
        controller._last_full -= 61
        controller._timer.setInterval(10)
        expired = []
        def finish():
            if destroyed:
                app.quit()
            else:
                QTimer.singleShot(10, finish)
        def timeout():
            expired.append(True)
            app.quit()
        QTimer.singleShot(20, finish)
        QTimer.singleShot(3000, timeout)
        try:
            app.exec()
        finally:
            controller.close()
        assert not expired and ref() is None
        assert destroyed == [gui_id] and finalized == [gui_id]
        assert collections and set(collections) == {gui_id}
        assert worker_ids[0] != gui_id
        assert not gc.isenabled() and controller._closed
        assert controller._callback not in gc.callbacks
        assert any('phase=begin' in line and 'sequence' in line for line in records), records
        assert any('phase=summary' in line and 'elapsed_ms' in line for line in records)
        assert any('async_workers_alive' in line and 'async_workers_pending' in line for line in records)
        assert any('phase=installed' in line and 'pyside' in line for line in records)
        assert not any('unexpected_worker' in line for line in records)
        gc.callbacks.remove(observe)
    """, platform)


def test_early_quit_notification_does_not_disable_collection_in_a_live_event_loop():
    run_probe("""
        import gc, logging, weakref
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication
        from rem_card.app.gui_gc import install_gui_gc

        app = QApplication([])
        controller = install_gui_gc(app, logger=logging.getLogger('probe'))
        controller._timer.setInterval(10)
        class Payload:
            pass
        refs = []
        def continued():
            app.aboutToQuit.emit()
            obj = Payload()
            obj.link = obj
            refs.append(weakref.ref(obj))
            controller._last_full -= 61
            QTimer.singleShot(250, app.quit)
        QTimer.singleShot(0, continued)
        try:
            app.exec()
            assert len(refs) == 1 and refs[0]() is None
            assert not gc.isenabled()
        finally:
            controller.close()
        assert not controller._timer.isActive() and controller._callback not in gc.callbacks
    """)


def test_worker_request_rejected_and_explicit_worker_gc_diagnosed_without_qt_access():
    run_probe("""
        import gc
        import logging
        import threading
        from rem_card.app.gui_gc import install_gui_gc
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        records = []
        class Recorder(logging.Handler):
            def emit(self, record):
                records.append(record.getMessage())
        log = logging.Logger('probe')
        log.addHandler(Recorder())
        controller = install_gui_gc(app, logger=log)
        gc.collect()  # No widgets/garbage Qt cycles in this diagnostic scenario.
        errors = []
        def forbidden():
            errors.append('Qt inspected on worker')
            raise AssertionError()
        controller._window_classes = forbidden
        def worker():
            try:
                controller.collect()
            except RuntimeError:
                errors.append('rejected')
            gc.collect(0)
        thread = threading.Thread(target=worker)
        thread.start()
        thread.join(5)
        assert not thread.is_alive()
        assert errors == ['rejected'], errors
        assert any('phase=collection_request_rejected' in line for line in records), records
        assert any('phase=unexpected_worker_collection' in line and 'stack' in line for line in records)
        controller.close()
        controller.close()
        assert not gc.isenabled()
    """)


def test_minor_generation_schedule_reentrancy_and_reenabled_gc():
    run_probe("""
        import gc
        import logging
        from unittest.mock import Mock
        from rem_card.app.gui_gc import install_gui_gc
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        log = Mock()
        controller = install_gui_gc(app, logger=log)
        gc.collect()
        actual_collect = gc.collect
        generations = []
        def collect(generation):
            generations.append(generation)
            return actual_collect(generation)
        gc.collect = collect
        gc.set_threshold(1, 1, 1)
        for _ in range(10):
            for i in range(100):
                cycle = []
                cycle.append(cycle)
            del cycle
            controller._poll()
        assert generations == [0] * 9 + [1], generations
        gc.collect = actual_collect
        calls = []
        class Reentrant:
            def __del__(self):
                calls.append(controller.collect())
        obj = Reentrant()
        obj.cycle = obj
        del obj
        # Also guard an externally initiated GUI collection, not just our own.
        gc.collect()
        assert calls == [0], calls
        assert not controller._collecting and not controller._gc_active
        gc.enable()
        controller._poll()
        assert not gc.isenabled() and log.error.called
        controller.close()
    """)


def test_collection_continues_when_diagnostics_fail():
    run_probe("""
        import gc
        from unittest.mock import Mock
        from rem_card.app.gui_gc import install_gui_gc
        from PySide6.QtWidgets import QApplication
        app = QApplication([])
        log = Mock()
        log.info.side_effect = OSError('diagnostic storage unavailable')
        controller = install_gui_gc(app, logger=log)
        controller._application = Mock()
        controller._application.topLevelWidgets.side_effect = RuntimeError('diagnostic failure')
        released = []
        class Cycle:
            def __del__(self):
                released.append(True)
        obj = Cycle()
        obj.cycle = obj
        del obj
        controller.collect()
        assert released == [True] and not controller._collecting
        controller.close()
    """)


def test_routine_gc_volume_detail_expiry_and_slow_failure_diagnostics():
    run_probe("""
        import gc
        import logging
        import time
        from types import SimpleNamespace
        from rem_card.app import gui_gc
        from rem_card.app.compact_logging import enable_detailed_text_logs
        from PySide6.QtWidgets import QApplication

        app = QApplication([])
        records = []
        class Recorder(logging.Handler):
            def emit(self, record):
                records.append((record.levelname, record.getMessage()))
        log = logging.Logger('probe')
        log.addHandler(Recorder())
        controller = gui_gc.install_gui_gc(app, logger=log)
        now = [0.0]
        gui_gc.time = SimpleNamespace(monotonic=lambda: now[0], perf_counter=time.perf_counter)
        controller._summary_started = 0.0
        controller._detail_policy._clock = lambda: now[0]
        gc.collect = lambda generation: 2
        for minute in range(60):
            now[0] = minute * 60
            assert controller.collect(2, reason='periodic_full') == 2
        assert len(records) <= 73
        assert any("last_full_gc" in line and "allocated_blocks" in line and "age_sec" in line
                   for _, line in records)
        assert sum(len(line.encode()) for _, line in records) < 20_000
        starts = [line for _, line in records if 'phase=begin' in line]
        assert len(starts) == 60 and all('windows' not in line for line in starts)
        assert not any('phase=end' in line for _, line in records)

        enable_detailed_text_logs(1800)
        controller.collect(2, reason='periodic_full')
        assert 'phase=end' in records[-1][1] and 'windows' in records[-1][1]
        now[0] += 1801
        before = len(records)
        controller.collect(2, reason='periodic_full')
        assert not any('phase=end' in line for _, line in records[before:])

        def slow(generation):
            time.sleep(0.12)
            return 3
        gc.collect = slow
        controller.collect(0, reason='allocation_threshold')
        assert records[-1][0] == 'WARNING' and 'phase=end' in records[-1][1]
        assert 'elapsed_ms' in records[-1][1] and 'windows' in records[-1][1]
        def failed(generation):
            raise RuntimeError('synthetic collector failure')
        gc.collect = failed
        try:
            controller.collect(2, reason='periodic_full')
        except RuntimeError:
            pass
        else:
            raise AssertionError('collection exception must propagate')
        assert records[-1][0] == 'ERROR' and 'phase=failed' in records[-1][1]
        assert not controller._collecting
        controller.close()
    """)


def test_every_generation_waits_for_idle_and_resumes_after_runtime_blockers():
    run_probe("""
        import gc
        import logging
        import time
        from types import SimpleNamespace
        from rem_card.app.gui_gc import (
            USER_IDLE_SEC, install_gui_gc,
        )
        from PySide6.QtCore import QEvent, Qt
        from PySide6.QtGui import QKeyEvent
        from PySide6.QtWidgets import QApplication, QDialog, QWidget

        app = QApplication([])
        controller = install_gui_gc(app, logger=logging.getLogger('probe'))
        root = QWidget()
        root.container = SimpleNamespace(
            data_service=SimpleNamespace(is_write_queue_idle=lambda: True)
        )
        root.show()
        app.processEvents()

        actual_collect = gc.collect
        collected = []
        gc.collect = lambda generation=2: collected.append(generation) or 0
        try:
            # Input is observed by the application event filter. Every pending
            # generation remains pending until the complete idle gate passes.
            QApplication.sendEvent(
                root,
                QKeyEvent(QEvent.Type.KeyPress, Qt.Key_A, Qt.NoModifier),
            )
            for generation in (0, 1, 2):
                controller._due_collection = lambda _now, value=generation: (value, 'test')
                controller._poll()
            assert collected == [], collected

            # A prolonged deferral must not force a slow finalizer during input.
            controller._deferred_since = time.monotonic() - 3600
            controller._due_collection = lambda _now: (0, 'test')
            controller._poll()
            assert collected == []
            collected.clear()

            controller._last_user_activity -= USER_IDLE_SEC + 1
            controller._deferred_since = time.monotonic() - 3600
            root._busy = True
            controller._poll()
            assert collected == []
            root._busy = False

            root._card_ui_prewarmer = SimpleNamespace(active=True)
            controller._poll()
            assert collected == []
            root._card_ui_prewarmer.active = False

            root.container.data_service.is_write_queue_idle = lambda: False
            controller._poll()
            assert collected == []
            root.container.data_service.is_write_queue_idle = lambda: True

            dialog = QDialog(root)
            dialog.setWindowModality(Qt.ApplicationModal)
            dialog.open()
            app.processEvents()
            assert app.activeModalWidget() is dialog
            controller._poll()
            assert collected == []
            dialog.close()
            app.processEvents()

            for generation in (0, 1, 2):
                controller._due_collection = lambda _now, value=generation: (value, 'test')
                controller._poll()
            assert collected == [0, 1, 2], collected

            previous_activity = controller._last_user_activity
            controller.close()
            QApplication.sendEvent(
                root,
                QKeyEvent(QEvent.Type.KeyPress, Qt.Key_B, Qt.NoModifier),
            )
            assert controller._last_user_activity == previous_activity
            assert not controller._timer.isActive()
        finally:
            gc.collect = actual_collect
            if not controller._closed:
                controller.close()
    """)


def test_balance_icons_skip_exists_probe_and_are_loaded_once():
    run_probe("""
        import os
        from types import SimpleNamespace
        from rem_card.ui.rem_card_sectors import sector_3a
        from PySide6.QtWidgets import QApplication

        app = QApplication([])
        actual_pixmap = sector_3a.QPixmap
        path_loads = []

        def forbidden_exists(_path):
            raise AssertionError('sector_3a must not probe icon existence')

        def observed_pixmap(source=None):
            if isinstance(source, (str, os.PathLike)):
                path_loads.append(os.fspath(source))
            return actual_pixmap() if source is None else actual_pixmap(source)

        sector_3a.os = SimpleNamespace(path=SimpleNamespace(
            abspath=os.path.abspath,
            dirname=os.path.dirname,
            exists=forbidden_exists,
            join=os.path.join,
        ))
        sector_3a.QPixmap = observed_pixmap
        sector_3a._BALANCE_ICON_CACHE.clear()
        first = sector_3a.Sector3a()
        second = sector_3a.Sector3a()
        assert len(path_loads) == 5, path_loads
        assert set(sector_3a._BALANCE_ICON_CACHE) == {
            'balans_infuzia.png', 'balans_preparat.png', 'balans_blood.png',
            'balans_plasma.png', 'diet.png',
        }
        assert all(not pixmap.isNull() for pixmap in sector_3a._BALANCE_ICON_CACHE.values())
        first.close()
        second.close()
    """)
