from html import escape

from PySide6.QtCore import QObject, Slot

from .async_call import AsyncCallThread
from .custom_message_box import CustomMessageBox


class CardUndoPreview(QObject):
    """Deliver the central history lookup back to the card's UI thread."""

    def __init__(self, owner, read, on_preview, on_error):
        super().__init__(owner)
        self._on_preview = on_preview
        self._on_error = on_error
        worker = AsyncCallThread(read)
        worker.succeeded.connect(self._show)
        worker.failed.connect(self._fail)
        try:
            worker.start()
        except Exception as error:
            self._fail(error)

    @Slot(object)
    def _show(self, preview):
        try:
            self._on_preview(preview)
        finally:
            self.deleteLater()

    @Slot(object)
    def _fail(self, error):
        try:
            self._on_error(error)
        finally:
            self.deleteLater()


def confirm_card_undo(parent, preview, *, changed=False):
    prefix = "Данные изменились. Проверьте новое действие.\n\n" if changed else ""
    if preview is None:
        CustomMessageBox.information(parent, "Отмена внесения", prefix + "Нет сохранённых внесений для отмены.")
        return False
    if preview["before"] is None:
        effect = "Удалить внесённые данные?"
    elif preview["current"] is None:
        effect = "Восстановить удалённую запись?"
    else:
        effect = "Восстановить предыдущие значения?"
    message = prefix + preview["description"] + "\n\n" + effect
    return CustomMessageBox.question(
        parent, "Отмена внесения", "<p>" + escape(message).replace("\n", "<br>") + "</p>",
    ) == CustomMessageBox.Yes
