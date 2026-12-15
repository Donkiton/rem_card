from PySide6.QtCore import QTimer
from shiboken6 import isValid

from rem_card.app.sqlite_shared import QueuedWriteDeadlineExceeded
from rem_card.services.clinical_write import (
    ClinicalJournalBusy, ClinicalOrderDependencyPending, is_retryable_clinical_failure,
)
from rem_card.services.concurrency import DataConflictError
from rem_card.services.write_dispatch import service_write_failure_state
from rem_card.ui.shared.custom_message_box import CustomMessageBox


def defer_clinical_intake_exit(window, containers, resume, stay):
    """Keep the role available until inputs have reached the local journal."""
    if getattr(window, "_clinical_intake_exit_waiting", False):
        return True
    probes = []
    for container in containers:
        service = getattr(container, "data_service", None)
        state = getattr(service, "clinical_intake_exit_state", None)
        if callable(state):
            initial = state()
            if isinstance(initial, tuple):
                probes.append((state, initial))
    if not any(pending or notice for _, (pending, notice, _) in probes):
        return False
    window._clinical_intake_exit_waiting = True

    def check():
        states = [(initial, read()) for read, initial in probes]
        rejected = any(initial[1] or current[1] or initial[2] != current[2] for initial, current in states)
        if not rejected and any(current[0] for _, current in states):
            QTimer.singleShot(25, window, check)
            return
        window._clinical_intake_exit_waiting = False
        if rejected:
            stay()
        else:
            resume()

    QTimer.singleShot(25, window, check)
    return True


def show_clinical_write_failure(parent, error, *, message, refresh=None, retry=None, discard=None, fallback=None):
    discard = discard or getattr(error, "discard_clinical_write", None)
    retry = retry or getattr(error, "retry_clinical_write", None)
    if isinstance(error, DataConflictError) and refresh is not None:
        response = CustomMessageBox.warning_with_actions(
            parent, "Данные изменились", f"{message}\n\nДанные изменились. Обновите карту или вкладку.",
            [("Обновить", CustomMessageBox.Ok)],
        )
        if response == CustomMessageBox.Ok:
            refresh()
            if discard is not None:
                discard()
        return

    if service_write_failure_state(error) == "unknown":
        CustomMessageBox.warning(
            parent, "Результат записи не подтверждён",
            f"{message}\n\nПроверьте данные после восстановления связи или повторного входа.",
        )
        return

    if is_retryable_clinical_failure(error) and retry is not None:
        if isinstance(error, (ClinicalOrderDependencyPending, ClinicalJournalBusy)):
            hint = str(error)
        elif isinstance(error, QueuedWriteDeadlineExceeded):
            hint = "Истекло время ожидания записи. Можно повторить попытку."
        else:
            hint = "База данных занята."
        response = CustomMessageBox.warning_with_actions(
            parent, "Не удалось сохранить", f"{message}\n\n{hint}",
            [("Повторить запись", CustomMessageBox.Retry), ("Отменить", CustomMessageBox.Cancel)],
        )
        if response == CustomMessageBox.Retry:
            retry()
        elif response == CustomMessageBox.Cancel and discard is not None:
            discard()
        return

    if fallback is not None:
        fallback(error)
    else:
        CustomMessageBox.critical(parent, "Ошибка", f"{message} {error}")


def show_detached_clinical_write_failure(widget, error, *, message, admission_id, discard=None):
    if not isValid(widget):
        return
    parent = widget.window()
    message = f"Карта №{admission_id}. {message}"
    if isinstance(error, DataConflictError):
        CustomMessageBox.warning(
            parent, "Данные изменились", f"{message}\n\nОткройте исходную карту для проверки данных.",
        )
        return
    show_clinical_write_failure(
        parent, error, message=message, retry=getattr(error, "retry_clinical_write", None), discard=discard,
    )


def refresh_clinical_write_context(service, refresh, admission_id=None):
    prepare = getattr(service, "prepare_clinical_conflict_refresh", None)
    if callable(prepare):
        prepare(admission_id)
    refresh()


def submit_clinical_write(service, description, operation, on_success, on_error):
    enqueue = getattr(service, "enqueue_write", None)
    if callable(enqueue):
        notified = False

        def success(result=None):
            nonlocal notified
            notified = True
            on_success(result)

        def failure(error):
            nonlocal notified
            notified = True
            on_error(error)

        try:
            enqueue(description=description, operation=operation, on_success=success, on_error=failure)
        except Exception as error:
            if notified:
                raise
            on_error(error)
        return
    try:
        result = operation()
    except Exception as error:
        on_error(error)
    else:
        on_success(result)
