"""Подготовка данных перед открытием диалога без ожидания БД в Qt."""
from PySide6.QtCore import QEvent, QObject, Qt, QTimer, Slot
from PySide6.QtWidgets import QProgressDialog

from rem_card.ui.shared.async_call import AsyncCallThread


class DialogPreparation(QObject):
    """Один запрос на виджет. Скрытие страницы отменяет показ результата."""

    PROGRESS_DELAY_MS = 350

    @classmethod
    def start_read(cls, owner, title, read, ready, failed, *, inline_cancel=None):
        if getattr(owner, "_dialog_preparation", None) is not None:
            return False
        task = cls(owner, title, read, ready, failed, inline_cancel)
        owner._dialog_preparation = task
        try:
            task.worker.start()
        except Exception as exc:
            task._failed(exc)
            return False
        return True

    def __init__(self, owner, title, read, ready, failed, inline_cancel):
        super().__init__(owner)
        self._owner = owner
        self._ready = ready
        self._failed_callback = failed
        self.worker = AsyncCallThread(read)
        self.worker.succeeded.connect(self._loaded, Qt.QueuedConnection)
        self.worker.failed.connect(self._failed, Qt.QueuedConnection)
        owner.installEventFilter(self)
        self._inline_cancel = inline_cancel
        if inline_cancel is not None:
            inline_cancel.clicked.connect(self.discard)
            self._timer = QTimer(self)
            self._timer.setSingleShot(True)
            self._timer.timeout.connect(inline_cancel.show)
            self._timer.start(self.PROGRESS_DELAY_MS)
        else:
            self._progress = QProgressDialog("Загрузка данных…", "Отмена", 0, 0, owner)
            self._progress.setWindowTitle(title)
            self._progress.setWindowModality(Qt.WindowModal)
            self._progress.setMinimumDuration(self.PROGRESS_DELAY_MS)
            self._progress.canceled.connect(self.discard)
            self._progress.setValue(0)

    def eventFilter(self, watched, event):
        if watched is self._owner and event.type() in (QEvent.Hide, QEvent.Close):
            self.discard()
        return super().eventFilter(watched, event)

    @Slot()
    def discard(self):
        if self._owner is None:
            return
        self.worker.quit()
        self._owner.removeEventFilter(self)
        self._owner._dialog_preparation = None
        self._owner = None
        self._ready = self._failed_callback = None
        if self._inline_cancel is not None:
            self._timer.stop()
            self._inline_cancel.clicked.disconnect(self.discard)
            self._inline_cancel.hide()
        else:
            self._progress.reset()
            self._progress.deleteLater()
        self.deleteLater()

    @Slot(object)
    def _loaded(self, result):
        if self._owner is not None:
            ready, failed = self._ready, self._failed_callback
            self.discard()
            try:
                ready(result)
            except Exception as exc:
                failed(exc)

    @Slot(object)
    def _failed(self, error):
        if self._owner is not None:
            failed = self._failed_callback
            self.discard()
            failed(error)
