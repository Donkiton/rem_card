"""Resolve unfinished clinical writes when the matching workplace opens."""

from __future__ import annotations

from collections import deque
from datetime import datetime
from functools import partial

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QPushButton
from rem_card.app.write_operation_diagnostics import safe_write_metric, write_diagnostic_fields
from rem_card.ui.shared.clinical_write_dialog import discard_clinical_write
from rem_card.ui.shared.custom_message_box import CustomMessageBox


_MESSAGES = {
    "validation_rejected": "Запись не сохранилась из-за ошибки ввода. Проверьте данные в карте. "
                           "Если нужно, исправьте их и сохраните заново. "
                           "Нажмите «Понятно», чтобы убрать напоминание.",
    "failed": "Запись не прошла. Проверьте данные в карте или отмените это действие.",
    "conflict": "Данные изменились. Сохранить это действие не удалось.\n"
                "Нажмите «Обновить» и проверьте запись в указанной карте. "
                "Программа не отправит действие повторно.",
    "unknown": "Пока не удалось подтвердить, прошла ли запись. RemCard повторит сверку при следующем входе.",
    "wrong_database": "Эта запись относится к другой базе. Проверьте выбранную базу и карту пациента.",
    "unreadable": "Не удалось прочитать ожидающие записи. Проверьте последние внесённые данные в карте.",
    "dependency_abandoned": "Предыдущее сохранение не было завершено и удалено из очереди. "
                            "Проверьте лист назначений перед новым сохранением.",
}


def show_recovered_writes(parent, service, records, is_current, refresh):
    remaining = deque(records)

    def advance():
        QTimer.singleShot(0, parent, show_next)

    def conflict_event(operation_id, phase):
        safe_write_metric("clinical_conflict_recovery", 1, phase=phase,
                          **write_diagnostic_fields({"operation_id": operation_id}))

    def removed(operation_id, conflict):
        if conflict:
            conflict_event(operation_id, "removed")
        if any(row.get("parent_operation_id") == operation_id for row in remaining):
            recheck_remaining()
        else:
            advance()

    def recheck_remaining():
        # A follow-up may now be abandoned. Recheck receipts before offering retry,
        # without reopening earlier records that were dismissed with Esc or X.
        pending_ids = {row.get("operation_id") for row in remaining}

        def rechecked(rows):
            if is_current():
                remaining.clear()
                remaining.extend(row for row in rows if row.get("operation_id") in pending_ids)
                advance()

        def unavailable(_error):
            if is_current():
                remaining.clear()
                remaining.append({"state": "unreadable"})
                advance()

        service.recover_clinical_writes(on_success=rechecked, on_error=unavailable)

    def show_next():
        if not is_current() or not remaining:
            return
        record = remaining.popleft()
        state = record.get("state", "unknown")
        operation_id = record.get("operation_id")
        admission_id = record.get("admission_id")
        subtitle = str(record.get("label") or "Запись в карте пациента")
        patient = record.get("patient_label") or (f"Внутренний номер госпитализации — {admission_id}" if admission_id else None)
        details = [str(value) for value in (patient, record.get("detail")) if value]
        if record.get("accepted_at"):
            try:
                saved_at = record["accepted_at"]
                if isinstance(saved_at, (int, float)):
                    accepted = datetime.fromtimestamp(saved_at)
                else:
                    accepted = datetime.fromisoformat(str(saved_at)).astimezone()
                details.append(f"Время ввода — {accepted:%d.%m.%Y в %H:%M:%S}")
            except (OSError, OverflowError, ValueError):
                pass
        if details:
            subtitle = "\n".join([subtitle, *details])
        buttons = [("Понятно", CustomMessageBox.Ok)]
        if state == "conflict":
            buttons = [("Обновить", CustomMessageBox.Ok)]
        elif state == "failed" and record.get("retryable") and operation_id:
            buttons = [("Повторить запись", CustomMessageBox.Retry), ("Отменить действие", CustomMessageBox.Cancel)]
        elif state in {"failed", "dependency_abandoned"} and operation_id:
            buttons.append(("Отменить действие", CustomMessageBox.Cancel))
        message = _MESSAGES.get(state, _MESSAGES["unknown"])
        if state == "conflict" and not patient:
            message = ("Данные изменились. Сохранить это действие не удалось.\n"
                       "Карту определить не удалось. «Обновить» запросит свежие данные без повторной отправки.")
        if state == "failed" and record.get("retryable"):
            message = "Запись не прошла. Можно повторить запись или отменить это действие."
        dialog = CustomMessageBox("Запись из предыдущего сеанса", f"{subtitle}\n\n{message}",
                                  "warning", parent=parent, action_buttons=buttons)
        dialog.setAttribute(Qt.WA_DeleteOnClose)
        for button in dialog.findChildren(QPushButton, "DialogOkBtn"):
            button.setAutoDefault(False)

        def finished(choice):
            if not is_current():
                return
            resolving_conflict = state == "conflict" and choice == CustomMessageBox.Ok
            acknowledged = state == "validation_rejected" and choice == CustomMessageBox.Ok
            cancelling = state in {"failed", "dependency_abandoned"} and choice == CustomMessageBox.Cancel
            if resolving_conflict:
                conflict_event(operation_id, "refresh_requested")
                refresh(admission_id)
            if operation_id and (acknowledged or resolving_conflict or cancelling):
                discard_clinical_write(
                    parent, partial(service.discard_recovered_clinical_write, operation_id),
                    message=subtitle, is_current=is_current, on_removed=partial(removed, operation_id, resolving_conflict),
                    on_deferred=advance,
                )
                return
            if state == "failed" and choice == CustomMessageBox.Retry and operation_id:
                def retry_failed(_exc):
                    if is_current():
                        remaining.appendleft(record)
                        recheck_remaining()

                def retried(_result):
                    if is_current():
                        refresh(admission_id)
                    advance()

                service.retry_recovered_clinical_write(operation_id, on_success=retried, on_error=retry_failed)
                return
            advance()

        dialog.finished.connect(finished)
        dialog.open()
        if state == "conflict":
            conflict_event(operation_id, "shown")

    show_next()
