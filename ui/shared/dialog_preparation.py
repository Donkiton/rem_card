"""Подготовка данных перед открытием диалога без ожидания БД в Qt."""
from PySide6.QtCore import QEvent, Qt, Slot
from PySide6.QtWidgets import QProgressDialog

from rem_card.ui.shared.async_call import AsyncCallThread


class DialogPreparation(QProgressDialog):
    """Один запрос на виджет. Скрытие страницы отменяет показ результата."""

    @classmethod
    def start_read(cls, owner, title, read, ready, failed):
        if getattr(owner, "_dialog_preparation", None) is not None:
            return False
        task = cls(owner, title, read, ready, failed)
        owner._dialog_preparation = task
        try:
            task.worker.start()
        except Exception as exc:
            task._failed(exc)
            return False
        return True

    def __init__(self, owner, title, read, ready, failed):
        super().__init__("Загрузка данных…", "Отмена", 0, 0, owner)
        self.setWindowTitle(title)
        self.setWindowModality(Qt.WindowModal)
        self.setMinimumDuration(350)
        self._owner = owner
        self._ready = ready
        self._failed_callback = failed
        self.worker = AsyncCallThread(read)
        self.worker.succeeded.connect(self._loaded, Qt.QueuedConnection)
        self.worker.failed.connect(self._failed, Qt.QueuedConnection)
        self.canceled.connect(self.discard)
        owner.installEventFilter(self)
        self.setValue(0)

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
        self.reset()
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
