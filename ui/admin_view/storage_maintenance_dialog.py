"""Reusable manual maintenance surface; role authorization belongs to its caller."""
from datetime import datetime

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView, QHBoxLayout, QHeaderView, QLabel, QPushButton,
    QTableWidget, QTableWidgetItem,
)

from rem_card.app.log_retention_policy import (
    CRASH_QUARANTINE_DAYS, CRASH_SUMMARY_DAYS, MAINTENANCE_DAYS, METRICS_DAYS,
    PROCESSED_CRASH_DAYS, TECHNICAL_AUDIT_DAYS, TEXT_LOG_DAYS,
)
from rem_card.services.storage_maintenance import Inspection, StorageMaintenanceService
from rem_card.ui.shared.async_call import AsyncCallThread
from rem_card.ui.shared.base_dialog import BaseStyledDialog
from rem_card.ui.styles.database_info_styles import apply_database_info_dialog_style


def _when(value):
    try:
        local = datetime.fromisoformat(value).astimezone()
    except (TypeError, ValueError, OverflowError):
        return "нет данных"
    # Windows strftime can return an empty string for a Cyrillic literal.
    return f"{local.day:02d}.{local.month:02d}.{local.year:04d} в {local.hour:02d}:{local.minute:02d}"


class StorageMaintenanceDialog(BaseStyledDialog):
    def __init__(self, root, parent=None):
        super().__init__("Обслуживание служебных файлов", parent)
        self.service = StorageMaintenanceService(root)
        self.inspection = None
        self.worker = None
        self.resize(1000, 640)
        self.setMinimumSize(760, 460)
        self.setSizeGripEnabled(True)
        self.path_label = QLabel(f"Папка базы: {self.service.root}")
        self.path_label.setTextFormat(Qt.PlainText)
        self.path_label.setWordWrap(True)
        self.path_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.content_layout.addWidget(self.path_label)
        self.history = QLabel("Загрузка последнего отчёта…")
        self.history.setTextFormat(Qt.PlainText)
        self.history.setWordWrap(True)
        self.history.setObjectName("DatabaseInfoCardValue")
        self.content_layout.addWidget(self.history)
        policy = QLabel(
            f"Сроки в днях   ·   Логи {TEXT_LOG_DAYS}   ·   Метрики {METRICS_DAYS}   ·   Технический аудит {TECHNICAL_AUDIT_DAYS}"
            f"   ·   Журнал обслуживания {MAINTENANCE_DAYS}\n"
            f"Обработанные отчёты {PROCESSED_CRASH_DAYS}   ·   Сводки {CRASH_SUMMARY_DAYS}   ·   Карантин отчётов {CRASH_QUARANTINE_DAYS}\n"
            "История проверок резервных копий 90   ·   Карантин блокировок 30   ·   Временные файлы 7"
        )
        policy.setObjectName("DatabaseInfoHint")
        policy.setWordWrap(True)
        self.content_layout.addWidget(policy)
        self.status = QLabel("Проверьте список перед запуском. Медицинские данные и резервные копии сохраняются.")
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        self.content_layout.addWidget(self.status)
        self.table = QTableWidget(0, 4)
        self.table.setObjectName("DatabaseInfoTable")
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.setTextElideMode(Qt.ElideMiddle)
        self.table.verticalHeader().hide()
        self.table.setHorizontalHeaderLabels(["Файл", "Действие", "Срок, дней", "Размер, КБ"])
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        for column in range(1, 4):
            self.table.horizontalHeader().setSectionResizeMode(column, QHeaderView.ResizeToContents)
        self.content_layout.addWidget(self.table, 1)
        row = QHBoxLayout()
        self.inspect_button = QPushButton("Инспектировать")
        self.clean_button = QPushButton("Выполнить обслуживание")
        self.clean_button.setEnabled(False)
        self.close_button = QPushButton("Закрыть")
        for button in (self.inspect_button, self.clean_button, self.close_button):
            button.setMinimumHeight(34)
            row.addWidget(button)
        self.content_layout.addLayout(row)
        self.inspect_button.clicked.connect(self.inspect_files)
        self.clean_button.clicked.connect(self.clean_files)
        self.close_button.clicked.connect(self.reject)
        apply_database_info_dialog_style(self)
        self._history_worker = AsyncCallThread(self.service.last_report)
        self._history_worker.succeeded.connect(self._history_loaded)
        self._history_worker.failed.connect(self._history_failed)
        self._history_worker.start()

    def _history_failed(self, error):
        if self._history_worker is not None:
            self.history.setText("Последний отчёт недоступен")
            self.history.setToolTip(str(error))

    def _history_loaded(self, report):
        if self._history_worker is not None:
            self._show_report(report)

    def _show_report(self, report):
        if not report:
            self.history.setText("Обслуживание ещё не проводилось")
            return
        states = {"started": "нет итогового отчёта", "failed": "ошибка",
                  "cancelled": "прервано", "finished": "завершено"}
        state = states.get(report.get("status"), "нет данных")
        errors = report.get("errors") or []
        warnings = list(report.get("index_warnings", {}).values())
        if warnings:
            state += " · Проверьте индексы сводок"
        text = (f"Последнее успешное обслуживание — {_when(report.get('last_success'))}\n"
                f"Последний запуск — {_when(report.get('at'))}, {state}")
        if "removed" in report and report.get("status") != "started":
            text += (f"\nОбработано: {report.get('processed', 0)}   ·   В карантин: {report.get('invalid', 0)}"
                     f"   ·   Удалено: {report['removed']} ({report.get('bytes', 0) / 1048576:.2f} МБ)"
                     f"   ·   Пропущено: {report.get('skipped', 0)}   ·   Ошибок: {report.get('error_count', len(errors))}")
        self.history.setText(text)
        self.history.setToolTip("\n".join(map(str, warnings[:3] + errors[:5])))

    def _start(self, callback):
        if self.worker is not None:
            return
        self.inspect_button.setEnabled(False)
        self.clean_button.setEnabled(False)
        self.worker = AsyncCallThread(callback)
        self.worker.succeeded.connect(self._completed)
        self.worker.failed.connect(self._failed)
        self.worker.finished.connect(self._finished)
        self.worker.start()

    def inspect_files(self):
        self.inspection = None
        self.table.setRowCount(0)
        self.status.setText("Инспекция служебных файлов…")
        self._start(self.service.inspect)

    def clean_files(self):
        if self.inspection is None or self.worker is not None:
            return
        preview = self.inspection
        self.inspection = None
        self.status.setText("Повторная проверка, обработка отчётов и удаление до 500 старых файлов…")
        self._start(lambda: self.service.clean(preview))

    def _completed(self, result):
        if isinstance(result, Inspection):
            self.inspection = result
            items = result.incoming + result.candidates
            self.table.setRowCount(len(items))
            for row, item in enumerate(items):
                action = f"Удалить · {item.category}" if item.days else "Обработать отчёт"
                for column, value in enumerate((item.relative_path, action, item.days or "—", f"{item.size / 1024:.1f}")):
                    cell = QTableWidgetItem(str(value))
                    cell.setToolTip(str(value))
                    self.table.setItem(row, column, cell)
            text = (f"К обработке: {len(result.incoming)}. К удалению: {len(result.candidates)} "
                    f"({result.bytes / 1048576:.2f} МБ, до 500 за проход). Без изменений: {result.preserved}.")
            if result.truncated or result.errors:
                text += " Инспекция неполная; очистка недоступна. " + "\n".join(result.errors[:3])
            self.status.setText(text)
        else:
            self._history_worker = None
            self._show_report(result)
            self.table.setRowCount(0)
            self.status.setText(
                f"Удалено: {result['removed']}. Осталось за пределами прохода: {result['remaining']}. "
                + ("Отчёт в logs/maintenance." if result['report_written'] else "Итоговый отчёт не записан.")
                + ("\n" + result["errors"][0][:150] if result["errors"] else "")
            )

    def _failed(self, error):
        self.inspection = None
        self.status.setText(f"Обслуживание не завершено: {error}")

    def _finished(self):
        self.worker = None
        self.inspect_button.setEnabled(True)
        preview = self.inspection
        self.clean_button.setEnabled(bool(preview and (preview.candidates or preview.incoming)
                                          and not preview.errors and not preview.truncated))

    def reject(self):
        if self.worker is not None:
            self.status.setText("Дождитесь завершения текущей операции.")
            return
        super().reject()

    def closeEvent(self, event):
        if self.worker is not None:
            event.ignore()
            return
        super().closeEvent(event)
