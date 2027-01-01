from rem_card.ui.styles.theme_runtime import set_widget_style
from html import escape
from datetime import datetime
from shiboken6 import isValid
from rem_card.services.clinical_write import clinical_write
from rem_card.services.write_dispatch import service_write_failure_state
from rem_card.ui.shared.clinical_write_dialog import (
    show_clinical_write_failure, show_detached_clinical_write_failure, submit_clinical_write,
)

from PySide6.QtWidgets import QWidget, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit, QPushButton
from PySide6.QtCore import Qt, QTimer, Signal
from rem_card.app.logger import logger
from rem_card.ui.shared.base_sector import BaseSectorWidget
from rem_card.ui.shared.async_call import AsyncCallThread
from rem_card.ui.styles.context_menu_style import install_russian_line_edit_context_menu
from rem_card.ui.styles.theme import COLOR_DANGER

class Sector7vit_b(BaseSectorWidget):
    notice_saved = Signal(dict)

    def __init__(self, parent=None, *, role: str = "doctor"):
        super().__init__("7vit_b", parent)
        self.role = str(role or "doctor").lower()
        self.editable = self.role not in ("nurse", "медсестра")
        self.remcard_service = None
        self.admission_id = None
        self.shift_date = None
        self._forced_read_only = False
        self._loaded_number = ""
        self._loaded_revision = None
        self._notice_generation = 0
        self._notice_worker = None
        self._notice_request = None
        self._notice_closed = False
        self._notice_save = None
        self._saved_timer = QTimer(self)
        self._saved_timer.setSingleShot(True)
        self.label.hide() # Скрываем стандартный заголовок
        self.setFrameStyle(BaseSectorWidget.NoFrame)
        set_widget_style(self, "background: transparent;")
        self.setup_ui()

    def setup_ui(self):
        # Общий контейнер
        self.main_container = QWidget()
        self.main_container.setObjectName("sector_7vit_b_main_container")
        self.main_layout_v = QVBoxLayout(self.main_container)
        self.main_layout_v.setContentsMargins(9, 1, 3, 5)
        self.main_layout_v.setSpacing(0)
        
        # 1. Шапка
        self.header_lbl = QLabel("Экстренное извещение")
        self.header_lbl.setObjectName("sector_header")
        self.header_lbl.setAlignment(Qt.AlignCenter)
        self.header_lbl.setFixedHeight(30)
        self.main_layout_v.addWidget(self.header_lbl)

        # 2. Область данных
        self.data_area = QWidget()
        self.data_area.setObjectName("sector_data_area")
        self.data_layout = QVBoxLayout(self.data_area)
        self.data_layout.setContentsMargins(8, 7, 8, 7)
        self.data_layout.setSpacing(6)
        self._init_notice_controls()
        self._saved_timer.timeout.connect(self.status_label.clear)
        
        self.main_layout_v.addWidget(self.data_area, 1)

        # Применяем QSS стили
        set_widget_style(self.main_container, """
            QWidget#sector_7vit_b_main_container {
                background-color: #f8f9fa;
            }
            QLabel#sector_header {
                font-weight: bold; 
                font-size: 13px;
                color: #2c3e50; 
                background-color: #e9ecef;
                border-top: 1.5px solid #bdc3c7;
                border-left: 1.5px solid #bdc3c7;
                border-right: 1.5px solid #bdc3c7;
                border-bottom: 0.5px solid #bdc3c7;
                border-top-left-radius: 5px;
                border-top-right-radius: 5px;
            }
            QWidget#sector_data_area {
                background-color: #f8f9fa;
                border-left: 1.5px solid #bdc3c7;
                border-right: 1.5px solid #bdc3c7;
                border-bottom: 1.5px solid #bdc3c7;
                border-bottom-left-radius: 5px;
                border-bottom-right-radius: 5px;
                border-top: none;
            }
            QLabel#notice_label {
                color: #495057;
                font-size: 12px;
                border: none;
                background: transparent;
            }
            QLabel#notice_value {
                color: #2c3e50;
                font-size: 14px;
                font-weight: bold;
                border: none;
                background: transparent;
            }
            QLabel#notice_status {
                color: #6c757d;
                font-size: 11px;
                border: none;
                background: transparent;
            }
            QLineEdit#notice_edit {
                min-height: 24px;
                border: 1px solid #ced4da;
                border-radius: 4px;
                padding: 2px 6px;
                background: #ffffff;
                color: #212529;
            }
            QPushButton#notice_save_btn {
                min-height: 26px;
                border: 1px solid #adb5bd;
                border-radius: 4px;
                background: #ffffff;
                color: #2c3e50;
                font-weight: bold;
                padding: 2px 8px;
            }
            QPushButton#notice_save_btn:hover {
                background: #e9ecef;
            }
            QPushButton#notice_save_btn:disabled {
                background: #e9ecef;
                color: #adb5bd;
            }
        """)

        self.set_content(self.main_container)

    def _init_notice_controls(self):
        self.title_label = QLabel("№ извещения: —")
        self.title_label.setObjectName("notice_value")
        if not self.editable:
            self.title_label.setTextFormat(Qt.RichText)
        self.title_label.setWordWrap(True)
        self.data_layout.addWidget(self.title_label)
        self.notice_value = self.title_label

        self.notice_edit = QLineEdit()
        self.notice_edit.setObjectName("notice_edit")
        self.notice_edit.setPlaceholderText("Номер")
        install_russian_line_edit_context_menu(self.notice_edit)
        self.notice_edit.textChanged.connect(self._on_text_changed)

        self.save_btn = QPushButton("Сохранить")
        self.save_btn.setObjectName("notice_save_btn")
        self.save_btn.clicked.connect(self._save_notice)

        self.status_label = QLabel("")
        self.status_label.setObjectName("notice_status")
        self.status_label.setWordWrap(True)

        if self.editable:
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(6)
            row.addWidget(self.notice_edit, 1)
            row.addWidget(self.save_btn, 0)
            self.data_layout.addLayout(row)

        self.data_layout.addWidget(self.status_label)
        self.data_layout.addStretch(1)
        self._apply_enabled_state()

    def _on_text_changed(self):
        if not self.editable:
            return
        self._apply_enabled_state()

    def _apply_enabled_state(self):
        can_edit = self.editable and not self._forced_read_only and bool(self.admission_id) and self._notice_save is None
        if hasattr(self, "notice_edit"):
            self.notice_edit.setEnabled(can_edit)
        if hasattr(self, "save_btn"):
            self.save_btn.setEnabled(can_edit and self._loaded_revision is not None and self.has_unsaved_changes())

    def has_unsaved_changes(self) -> bool:
        return bool(self.editable and self.notice_edit.text().strip() != self._loaded_number)

    def set_forced_read_only(self, read_only: bool):
        self._forced_read_only = bool(read_only)
        self._apply_enabled_state()

    def set_context(self, remcard_service, admission_id, shift_date=None):
        next_admission_id = int(admission_id) if admission_id else None
        context_changed = (
            self.remcard_service is not remcard_service
            or self.admission_id != next_admission_id
        )
        self.remcard_service = remcard_service
        self.admission_id = next_admission_id
        self.shift_date = shift_date
        if context_changed:
            self._notice_generation += 1
            self._notice_save = None
            self._loaded_revision = None
            self._saved_timer.stop()
            # A number belongs to the preceding admission until a fresh
            # snapshot or authoritative read arrives.  Never relabel it as
            # the new patient's number during that interval.
            self.set_notice_data("")
        if not self.admission_id:
            if context_changed or self._loaded_number:
                self.set_notice_data("")
            else:
                self._apply_enabled_state()
            return False
        self._apply_enabled_state()
        if context_changed:
            return self.refresh(force=True)
        return False

    def set_notice_data(self, number: str = "", entered_at=None, *, revision=None):
        # The card snapshot is display-only until the central read supplies a
        # revision. A late replica snapshot cannot supersede a confirmed value.
        if self._notice_save is not None or (revision is None and self._loaded_revision is not None):
            return
        self._loaded_revision = revision
        self._saved_timer.stop()
        value = str(number or "").strip()
        title_text = self._format_notice_text(value)
        edit_text = self.notice_edit.text().strip() if self.editable else value
        if (
            self._loaded_number == value
            and edit_text == value
            and self.notice_value.text() == title_text
        ):
            # An unchanged (including empty) value is still a completed load.
            self.status_label.setText("")
            self._apply_enabled_state()
            return
        self._loaded_number = value
        if self.editable:
            was_blocked = self.notice_edit.blockSignals(True)
            self.notice_edit.setText(value)
            self.notice_edit.blockSignals(was_blocked)
        self.notice_value.setText(title_text)
        self.status_label.setText("")
        self._apply_enabled_state()

    def _format_notice_text(self, value: str) -> str:
        if not self.editable and value:
            return (
                '<span style="color: #2c3e50;">№ извещения:</span> '
                f'<span style="color: {COLOR_DANGER};">{escape(value)}</span>'
            )
        return f"№ извещения: {value or '—'}"

    def refresh(self, *, force: bool = False, reconcile_draft=False):
        if self._notice_save is not None or self._notice_closed:
            return False
        if not self.remcard_service or not self.admission_id:
            self.set_notice_data("")
            return True
        if self.has_unsaved_changes() and self._loaded_revision is not None and not force:
            self._apply_enabled_state()
            return False
        request = self._notice_request
        if (
            self._notice_worker is not None
            and request is not None
            and request["generation"] == self._notice_generation
            and request["service"] is self.remcard_service
            and request["admission_id"] == self.admission_id
        ):
            return False

        request = {
            "reconcile_draft": reconcile_draft,
            "generation": self._notice_generation,
            "service": self.remcard_service,
            "admission_id": self.admission_id,
        }
        self._notice_request = request
        if not self._loaded_number and not self.has_unsaved_changes():
            self.status_label.setText("Загрузка номера извещения...")
        worker = AsyncCallThread(self._load_notice, request["service"], request["admission_id"])
        worker._sector_7vit_b_request = request
        self._notice_worker = worker
        # Bound QObject slots are disconnected with this sector when a parent
        # layout destroys it.  The request is owned by the worker so queued
        # completions still identify their original A/B/A context.
        worker.succeeded.connect(self._on_notice_loaded)
        worker.failed.connect(self._on_notice_failed)
        worker.finished.connect(self._on_notice_finished)
        worker.start()
        # Данные с центральной БД никогда не читаются из UI-потока. Пока
        # запрос выполняется, вызывающий код может показать номер из снимка
        # карты, не выдавая его за ответ authoritative-read.
        return False

    @staticmethod
    def _load_notice(service, admission_id):
        try:
            return dict(service.get_emergency_notice(admission_id, force_central=True) or {})
        except TypeError:
            return dict(service.get_emergency_notice(admission_id) or {})

    def _notice_request_is_current(self, request, worker) -> bool:
        return bool(
            not self._notice_closed
            and request is self._notice_request
            and worker is self._notice_worker
            and request["generation"] == self._notice_generation
            and request["service"] is self.remcard_service
            and request["admission_id"] == self.admission_id
        )

    def _on_notice_loaded(self, data):
        worker = self.sender()
        request = getattr(worker, "_sector_7vit_b_request", None)
        if not self._notice_request_is_current(request, worker):
            return
        data = data or {}
        if self.has_unsaved_changes():
            if request["reconcile_draft"] or self._loaded_revision is None:
                self._loaded_revision = data.get("revision")
                self._loaded_number = str(data.get("number") or "").strip()
                self.notice_value.setText(self._format_notice_text(self._loaded_number))
            self.status_label.setText("")
            self._apply_enabled_state()
            return
        self.set_notice_data(data.get("number", ""), revision=data.get("revision"))

    def _on_notice_failed(self, exc):
        worker = self.sender()
        request = getattr(worker, "_sector_7vit_b_request", None)
        if not self._notice_request_is_current(request, worker):
            return
        logger.warning("Не удалось загрузить номер экстренного извещения: %s", exc)
        # Не очищаем последнее достоверно показанное значение и не заменяем
        # ошибку нулевым номером.
        self.status_label.setText("Не удалось обновить номер извещения")
        self._apply_enabled_state()

    def _on_notice_finished(self):
        worker = self.sender()
        if worker is self._notice_worker:
            self._notice_worker = None
            self._notice_request = None

    def shutdown(self):
        self._saved_timer.stop()
        self._notice_closed = True
        self._notice_generation += 1
        worker = self._notice_worker
        self._notice_worker = None
        self._notice_request = None
        if worker is not None:
            try:
                worker.quit()
            except Exception:
                pass

    def closeEvent(self, event):
        self.shutdown()
        super().closeEvent(event)

    def _save_notice(self):
        if (self._notice_closed or self._notice_save is not None or not self.save_btn.isEnabled()
                or not self.remcard_service or not self.admission_id or not self.has_unsaved_changes()):
            return
        service, admission_id = self.remcard_service, self.admission_id
        number = self.notice_edit.text().strip()
        command = clinical_write(
            service, "save_emergency_notice", admission_id, number,
            shift_date=self.shift_date, submitted_at=datetime.now(), expected_number=self._loaded_number,
            expected_revision=self._loaded_revision,
        )
        self._notice_generation += 1  # Ignore any read issued before this write.
        self._saved_timer.stop()
        self._notice_save = command
        self._apply_enabled_state()
        self.status_label.setText("Сохранение...")

        def current():
            return isValid(self) and not self._notice_closed and self._notice_save is command

        def success(result):
            if not current():
                # A reopened before the first A committed. Re-read its current
                # central state without applying an old callback to the new UI.
                if (isValid(self) and not self._notice_closed and self._notice_save is None
                        and self.remcard_service is service and self.admission_id == admission_id
                        and not self.has_unsaved_changes()):
                    self._notice_generation += 1
                    self.refresh(force=True)
                return
            self._notice_save = None
            saved = dict(result or {})
            saved.setdefault("number", number)
            self._loaded_revision = None
            self.set_notice_data(saved["number"], revision=saved.get("revision"))
            if self._loaded_revision is None:
                self.refresh(force=True)
            self.status_label.setText("Сохранено")
            self._saved_timer.start(2500)
            self.notice_saved.emit(saved)

        def failure(error):
            if not isValid(self) or self._notice_closed:
                return
            message = "Не удалось сохранить номер экстренного извещения."
            if not current():
                show_detached_clinical_write_failure(self, error, message=message, admission_id=admission_id)
                return
            self.status_label.setText("Ошибка сохранения")
            retry = getattr(error, "retry_clinical_write", None)
            retrying = False

            def repeat():
                nonlocal retrying
                if current():
                    retrying = True
                    self.status_label.setText("Сохранение...")
                    retry()

            def reload_notice():
                if current():
                    self._notice_save = None
                    self._loaded_revision = None
                    self._apply_enabled_state()
                    self.refresh(force=True, reconcile_draft=True)

            show_clinical_write_failure(
                self, error, message=message, refresh=reload_notice, retry=repeat if retry else None,
            )
            if current() and not retrying:
                if service_write_failure_state(error) == "unknown":
                    self.status_label.setText("Результат не подтверждён. Проверьте при повторном входе.")
                    return
                self._notice_save = None
                self._apply_enabled_state()

        submit_clinical_write(service, f"emergency_notice_save:{admission_id}", command, success, failure)
