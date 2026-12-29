import threading
import time
import weakref
from typing import Any, Callable, ClassVar

from PySide6.QtCore import QObject, Signal


def connect_worker_finished(worker, callback, *args):
    """Pass the original worker without keeping its Qt signal alive via its own slot."""
    reference = weakref.ref(worker)

    def finished():
        current = reference()
        if current is not None:
            callback(*args, current)

    worker.finished.connect(finished)


class AsyncCallThread(QObject):
    succeeded = Signal(object)
    failed = Signal(object)
    finished = Signal()
    _keepalive_lock: ClassVar[threading.Lock] = threading.Lock()
    _keepalive_threads: ClassVar[set] = set()
    _instances: ClassVar[weakref.WeakSet] = weakref.WeakSet()

    def __init__(self, fn: Callable[..., Any], /, *args, parent=None,
                 result_disposer: Callable[[Any], None] | None = None, **kwargs):
        super().__init__()
        self._fn = fn
        self._args = args
        self._kwargs = kwargs
        # A result can own temporary files.  If the receiving QWidget/QObject
        # has already been destroyed, Qt cannot deliver the signal; cleanup
        # must therefore live on the keepalive worker rather than the page.
        self._result_disposer = result_disposer
        self._keepalive_connected = False
        self._state_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._running = False
        self._cancel_requested = threading.Event()
        self._instances.add(self)

    def start(self, priority=None):
        del priority
        with self._state_lock:
            if self._running:
                return
            self._cancel_requested.clear()
            self._running = True
            self._thread = threading.Thread(target=self._run_wrapper, daemon=True)

        with self._keepalive_lock:
            self._keepalive_threads.add(self)
        if not self._keepalive_connected:
            self.finished.connect(self._release_keepalive)
            self._keepalive_connected = True
        try:
            self._thread.start()
        except Exception:
            with self._state_lock:
                self._running = False
                self._thread = None
            self._release_keepalive()
            raise

    def isRunning(self) -> bool:
        with self._state_lock:
            thread = self._thread
            return bool(self._running and thread is not None and thread.is_alive())

    def quit(self):
        self._cancel_requested.set()

    def requestInterruption(self):
        """Qt-compatible cancellation alias used by page shutdown hooks."""
        self.quit()

    def is_cancel_requested(self) -> bool:
        return self._cancel_requested.is_set()

    def wait(self, timeout_ms: int | None = None) -> bool:
        with self._state_lock:
            thread = self._thread
        if thread is None or thread is threading.current_thread():
            return True
        timeout = None if timeout_ms is None else max(0.0, timeout_ms / 1000.0)
        thread.join(timeout)
        stopped = not thread.is_alive()
        if stopped:
            self._release_keepalive()
        return stopped

    def terminate(self):
        self.quit()

    def _release_keepalive(self):
        with self._keepalive_lock:
            self._keepalive_threads.discard(self)

    @classmethod
    def shutdown_all(cls, timeout_ms: int | None = 2500) -> bool:
        with cls._keepalive_lock:
            workers = list(cls._keepalive_threads)

        if not workers:
            return True

        for worker in workers:
            try:
                worker.quit()
            except Exception:
                pass

        deadline = None if timeout_ms is None else time.monotonic() + max(0.0, timeout_ms / 1000.0)
        all_stopped = True
        for worker in workers:
            if deadline is None:
                remaining_ms = None
            else:
                remaining_ms = int(max(0.0, deadline - time.monotonic()) * 1000)
            try:
                stopped = worker.wait(remaining_ms)
            except Exception:
                stopped = False
            if stopped:
                worker._release_keepalive()
            else:
                all_stopped = False
        return all_stopped

    def _run_wrapper(self):
        try:
            result = self._fn(*self._args, **self._kwargs)
        except Exception as exc:
            try:
                self.failed.emit(exc)
            except RuntimeError:
                # QObject мог быть удален вместе с закрытым виджетом, пока
                # фоновая функция завершалась.
                pass
        else:
            try:
                self._emit_success(result)
            except RuntimeError:
                if self._result_disposer is not None:
                    try:
                        self._result_disposer(result)
                    except Exception:
                        pass
        finally:
            with self._state_lock:
                self._running = False
            try:
                self.finished.emit()
            except RuntimeError:
                self._release_keepalive()

    def _emit_success(self, result):
        """Small seam used to verify undeliverable-result ownership."""
        self.succeeded.emit(result)
