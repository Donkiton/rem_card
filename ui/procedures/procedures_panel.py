from __future__ import annotations
from rem_card.ui.styles.theme_runtime import set_widget_style

from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QSize, Qt, Slot
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from rem_card.data.dto.procedures_dto import ProcedureType
from rem_card.services.clinical_write import clinical_write
from rem_card.ui.procedures.procedure_editor_dialog import ProcedureEditorDialog, prepare_procedure_editor
from rem_card.ui.shared.dialog_preparation import DialogPreparation
from rem_card.ui.procedures.procedure_pdf_worker import ProcedurePdfWorker
from rem_card.ui.procedures.procedures_list_widget import ProceduresListWidget
from rem_card.ui.shared.async_call import AsyncCallThread
from rem_card.ui.shared.custom_message_box import CustomMessageBox
from rem_card.ui.shared.clinical_write_dialog import (
    refresh_clinical_write_context, show_clinical_write_failure, submit_clinical_write,
)
from rem_card.ui.shared.pdf_opener import open_pdf_file
from rem_card.ui.styles.component_styles import build_procedure_create_button_style


@dataclass(frozen=True)
class _ProceduresRefreshRequest:
    service: object
    admission_id: int
    generation: int
    context_key: tuple[int, int]


class ProceduresPanel(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.remcard_service = None
        self.admission_id = None
        self._pdf_worker = None
        self._write_pending = False
        self._refresh_worker = None
        self._refresh_request = None
        self._pending_refresh = None
        self._refresh_generation = 0
        self._display_context_key = None
        self._is_closing = False
        self._build_ui()

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        frame = QFrame()
        frame.setObjectName("procedures_frame")
        frame.setProperty("primaryClinicalSurface", True)
        set_widget_style(frame, """
            QFrame#procedures_frame {
                border: none;
                background-color: transparent;
            }
            QLabel#procedures_title {
                background-color: #e9ecef;
                border-top: 1.5px solid #bdc3c7;
                border-left: 1.5px solid #bdc3c7;
                border-right: 1.5px solid #bdc3c7;
                border-bottom: 0.5px solid #bdc3c7;
                border-top-left-radius: 5px;
                border-top-right-radius: 5px;
                padding: 0;
                font-weight: bold;
                font-size: 14px;
                color: #2c3e50;
            }
            QWidget#procedures_body {
                background-color: #f8f9fa;
                border-left: 1.5px solid #bdc3c7;
                border-right: 1.5px solid #bdc3c7;
                border-bottom: 1.5px solid #bdc3c7;
                border-top: none;
                border-bottom-left-radius: 5px;
                border-bottom-right-radius: 5px;
            }
            """
            + build_procedure_create_button_style())
        root.addWidget(frame, 1)

        layout = QVBoxLayout(frame)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.title_label = QLabel("Процедуры пациента")
        self.title_label.setObjectName("procedures_title")
        self.title_label.setAlignment(Qt.AlignCenter)
        self.title_label.setFixedHeight(30)
        layout.addWidget(self.title_label)

        body = QWidget()
        body.setObjectName("procedures_body")
        body.setAttribute(Qt.WA_StyledBackground, True)
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(12, 10, 12, 12)
        body_layout.setSpacing(10)
        layout.addWidget(body, 1)

        buttons = QHBoxLayout()
        self.add_cvc_btn = self._create_procedure_button("ЦВК", icon_name="cvk.png")
        self.add_cvc_btn.clicked.connect(self._create_cvc)
        self.add_lp_btn = self._create_procedure_button("Люмбальная пункция", icon_name="lumbpunk.png")
        self.add_lp_btn.clicked.connect(self._create_lumbar_puncture)
        self.add_transfusion_btn = self._create_procedure_button("Гемотрансфузия", icon_name="balans_blood.png")
        self.add_transfusion_btn.clicked.connect(self._create_transfusion)
        buttons.addWidget(self.add_cvc_btn)
        buttons.addWidget(self.add_lp_btn)
        buttons.addWidget(self.add_transfusion_btn)
        buttons.addStretch(1)
        body_layout.addLayout(buttons)

        self.list_widget = ProceduresListWidget()
        self.list_widget.open_requested.connect(self._open_procedure)
        self.list_widget.print_requested.connect(self._print_protocol_from_list)
        self.list_widget.cancel_requested.connect(self._cancel_procedure)
        body_layout.addWidget(self.list_widget, 1)

        self.status_label = QLabel("")
        self.status_label.setVisible(False)
        body_layout.addWidget(self.status_label)

    def _set_status(self, text: str):
        self.status_label.setText(text)
        self.status_label.setVisible(bool(text))

    def _create_procedure_button(self, text: str, *, icon_name: str = "") -> QPushButton:
        button = QPushButton(text)
        button.setObjectName("ProcedureCreateButton")
        button.setMinimumHeight(36)
        if icon_name:
            icon_path = Path(__file__).resolve().parents[2] / "icon" / icon_name
            if icon_path.exists():
                button.setIcon(QIcon(str(icon_path)))
                button.setIconSize(QSize(26, 26))
        return button

    def set_runtime_context(self, remcard_service=None, admission_id=None):
        if remcard_service is not None:
            self.remcard_service = remcard_service
        if admission_id is not None:
            self.admission_id = admission_id
        self.refresh()

    def refresh(self, *, invalidate=False):
        """Refresh procedures without blocking the Qt event loop.

        ``list_procedures`` also refreshes automatic transfusion statuses and
        can therefore perform a write.  Keep the complete facade call in the
        worker instead of moving only the final SELECT off the GUI thread.
        A single successor request is retained while a call is in flight;
        this keeps refreshes after edits while coalescing rapid notifications.
        """
        if self._is_closing:
            return
        self._resolve_runtime_context()
        context = self._normalized_context()
        pending = getattr(self, "_dialog_preparation", None)
        if pending is not None and (context is None or self._editor_key != (id(context[0]), context[1])):
            pending.discard()
        if context is None:
            self._refresh_generation += 1
            self._pending_refresh = None
            self._display_context_key = None
            self.list_widget.set_procedures([])
            self.list_widget.setEnabled(False)
            self._set_status("")
            return

        service, admission_id = context
        context_key = (id(service), admission_id)
        active = self._refresh_request
        if (not invalidate and active is not None and active.context_key == context_key
                and active.generation == self._refresh_generation):
            # Keep one follow-up to pick up concurrent edits. The current read
            # can still render the same card while notifications keep arriving.
            if self._pending_refresh is None:
                self._pending_refresh = active
            self.list_widget.setEnabled(False)
            self._set_status("Загрузка процедур...")
            return
        self._refresh_generation += 1
        request = _ProceduresRefreshRequest(service, admission_id, self._refresh_generation, context_key)
        if self._display_context_key != context_key:
            # Never leave actions for the previous patient enabled while a
            # switch is waiting for its own list to arrive.
            self._display_context_key = None
            self.list_widget.set_procedures([])
        self.list_widget.setEnabled(False)
        self._pending_refresh = request
        self._set_status("Загрузка процедур...")
        self._start_refresh_worker()

    def _normalized_context(self):
        service = self.remcard_service
        if not service or not self.admission_id:
            return None
        try:
            admission_id = int(self.admission_id)
        except (TypeError, ValueError):
            return None
        if not admission_id:
            return None
        return service, admission_id

    def _start_refresh_worker(self):
        if self._is_closing or self._refresh_worker is not None:
            return
        request = self._pending_refresh
        if request is None:
            return
        self._pending_refresh = None
        self._refresh_request = request
        worker = AsyncCallThread(request.service.list_procedures, request.admission_id)
        self._refresh_worker = worker
        worker.succeeded.connect(self._on_refresh_loaded)
        worker.failed.connect(self._on_refresh_failed)
        worker.finished.connect(self._on_refresh_finished)
        self.destroyed.connect(worker.quit)
        try:
            worker.start()
        except Exception as exc:
            # AsyncCallThread normally reports failures through ``failed``;
            # retain a safe path for a thread-start failure as well.
            self._on_refresh_failed(exc)
            self._on_refresh_finished()

    def _request_is_current(self, request) -> bool:
        if self._is_closing or request is None:
            return False
        self._resolve_runtime_context()
        current = self._normalized_context()
        return bool(
            current is not None
            and request.generation == self._refresh_generation
            and request.context_key == (id(current[0]), current[1])
            and request.service is current[0]
        )

    def _queue_context_refresh_if_needed(self, request):
        if self._is_closing or request is None or request.generation != self._refresh_generation:
            return
        # A parent can switch the admission without calling this panel's
        # setter.  Reconcile that change once the old read finishes.
        current = self._normalized_context()
        if current is None:
            self.refresh()
            return
        if request.service is not current[0] or request.admission_id != current[1]:
            self.refresh()

    @Slot(object)
    def _on_refresh_loaded(self, procedures):
        request = self._refresh_request
        if not self._request_is_current(request):
            self._queue_context_refresh_if_needed(request)
            return
        self.list_widget.set_procedures(procedures)
        self._display_context_key = request.context_key
        settled = self._pending_refresh is None
        self.list_widget.setEnabled(settled)
        if settled:
            self._set_status("")

    @Slot(object)
    def _on_refresh_failed(self, exc):
        request = self._refresh_request
        if not self._request_is_current(request):
            self._queue_context_refresh_if_needed(request)
            return
        if self._pending_refresh is None:
            self.list_widget.setEnabled(False)
            self._set_status("Ошибка загрузки процедур.")
            CustomMessageBox.warning(self, "Процедуры", str(exc))

    @Slot()
    def _on_refresh_finished(self):
        self._refresh_worker = None
        self._refresh_request = None
        self._start_refresh_worker()

    def _resolve_runtime_context(self):
        widget = self.parentWidget()
        while widget is not None:
            if hasattr(widget, "remcard_service"):
                self.remcard_service = getattr(widget, "remcard_service")
            if hasattr(widget, "current_admission_id"):
                self.admission_id = getattr(widget, "current_admission_id")
            widget = widget.parentWidget()

    def _create_cvc(self):
        if not self._ensure_context():
            return
        self._open_editor(procedure_id=None, procedure_type=ProcedureType.CVC.value)

    def _create_lumbar_puncture(self):
        if not self._ensure_context():
            return
        self._open_editor(procedure_id=None, procedure_type=ProcedureType.LUMBAR_PUNCTURE.value)

    def _create_transfusion(self):
        if not self._ensure_context():
            return
        self._open_editor(procedure_id=None, procedure_type=ProcedureType.TRANSFUSION.value)

    def _open_procedure(self, procedure_id: int):
        if not self._is_current_action(procedure_id):
            return
        self._open_editor(procedure_id=procedure_id, procedure_type=self.list_widget.displayed_type(procedure_id))

    def _open_editor(self, *, procedure_id, procedure_type: str):
        context = self._normalized_context()
        if self._is_closing or not context or getattr(self, "_dialog_preparation", None):
            return
        service, admission_id = context
        self._editor_key = (id(service), admission_id)

        def current():
            self._resolve_runtime_context()
            selected = self._normalized_context()
            return bool(not self._is_closing and selected and selected[0] is service and selected[1] == admission_id)

        def ready(prepared):
            if not current():
                return
            dialog = ProcedureEditorDialog(service, admission_id, prepared=prepared, parent=self)
            try:
                dialog.exec()
            finally:
                if current():
                    self.refresh(invalidate=True)

        def failed(exc):
            if current():
                CustomMessageBox.warning(self, "Процедуры", str(exc))

        message = {
            ProcedureType.TRANSFUSION.value: "Загрузка данных гемотрансфузии…",
            ProcedureType.LUMBAR_PUNCTURE.value: "Загрузка данных люмбальной пункции…",
            ProcedureType.CVC.value: "Загрузка данных ЦВК…",
        }.get(procedure_type, "Загрузка данных процедуры…")
        DialogPreparation.start_read(
            self, message,
            lambda: prepare_procedure_editor(service, admission_id, procedure_id, procedure_type),
            ready, failed, use_app_loading=True,
        )

    def _print_protocol_from_list(self, procedure_id: int):
        if not self._is_current_action(procedure_id):
            return
        try:
            bundle = self.remcard_service.get_procedure_bundle(int(procedure_id))
            procedure_type = bundle.procedure.procedure_type if bundle else ProcedureType.CVC.value
        except Exception:
            procedure_type = ProcedureType.CVC.value
        if procedure_type == ProcedureType.LUMBAR_PUNCTURE.value:
            document_kind = "lp_protocol"
        elif procedure_type == ProcedureType.TRANSFUSION.value:
            document_kind = "transfusion_protocol"
        else:
            document_kind = "cvc_protocol"
        self._print_document(int(procedure_id), document_kind)

    def _print_document(self, procedure_id: int, document_kind: str):
        if self._pdf_worker is not None and self._pdf_worker.isRunning():
            return
        try:
            pdf_path = Path(self.remcard_service.build_procedure_pdf_path(int(procedure_id), document_kind))
        except Exception as exc:
            CustomMessageBox.warning(self, "Печать", str(exc))
            return
        self._set_status("Формирование PDF...")
        self._pdf_worker = ProcedurePdfWorker(
            self.remcard_service,
            int(procedure_id),
            document_kind,
            pdf_path,
            parent=self,
        )
        self._pdf_worker.completed.connect(self._on_pdf_ready)
        self._pdf_worker.failed.connect(self._on_pdf_error)
        self._pdf_worker.finished.connect(self._clear_pdf_worker)
        self._pdf_worker.start()

    def _on_pdf_ready(self, pdf_path: str):
        self._set_status("PDF сформирован.")
        open_pdf_file(pdf_path, parent=self)

    def _on_pdf_error(self, message: str):
        self._set_status("Ошибка PDF.")
        CustomMessageBox.warning(self, "Печать", message)

    def _clear_pdf_worker(self):
        self._pdf_worker = None

    def _cancel_procedure(self, procedure_id: int):
        if self._write_pending or not self._is_current_action(procedure_id):
            return
        service, admission_id = self.remcard_service, self.admission_id
        procedure_id = int(procedure_id)
        revision = self.list_widget.displayed_revision(procedure_id)
        if revision is None:
            return

        answer = CustomMessageBox.question(
            self,
            "Отмена процедуры",
            "Отменить процедуру? Запись будет удалена.",
        )
        if answer != CustomMessageBox.Yes:
            return

        operation = clinical_write(service, "cancel_procedure", procedure_id, updated_by="doctor",
                                   expected_revision=revision)

        def is_current():
            self._resolve_runtime_context()
            return self.remcard_service is service and self.admission_id == admission_id

        def on_error(error):
            self._write_pending = False
            if is_current():
                self._set_status("Ошибка отмены.")
                show_clinical_write_failure(
                    self, error, message="Не удалось отменить процедуру.", retry=submit, discard=operation.discard,
                    refresh=lambda: refresh_clinical_write_context(service, self.refresh, admission_id),
                    fallback=self._finish_cancel_error,
                )

        def on_written(_result):
            if is_current():
                self._finish_cancel_success()
            else:
                self._write_pending = False

        def submit():
            if is_current() and not self._write_pending:
                self._write_pending = True
                self._set_status("Отмена процедуры...")
                submit_clinical_write(service, f"procedure_cancel_ui:{procedure_id}", operation, on_written, on_error)

        submit()

    def _finish_cancel_success(self):
        self._write_pending = False
        self._set_status("Процедура отменена.")
        self.refresh(invalidate=True)

    def _finish_cancel_error(self, exc: Exception):
        self._write_pending = False
        self._set_status("Ошибка отмены.")
        CustomMessageBox.warning(self, "Процедуры", str(exc))
        self.refresh()

    def _ensure_context(self) -> bool:
        self._resolve_runtime_context()
        if self._normalized_context() is not None:
            return True
        CustomMessageBox.warning(self, "Процедуры", "Сначала выберите пациента.")
        return False

    def _is_current_action(self, procedure_id: int) -> bool:
        if not self._ensure_context():
            return False
        context = self._normalized_context()
        if (
            self._is_closing
            or getattr(self, "_dialog_preparation", None) is not None
            or context is None
            or self._display_context_key != (id(context[0]), context[1])
            or not self.list_widget.isEnabled()
        ):
            return False
        try:
            return self.list_widget.displayed_revision(int(procedure_id)) is not None
        except (TypeError, ValueError):
            return False

    def closeEvent(self, event):
        self._is_closing = True
        self._pending_refresh = None
        worker = self._refresh_worker
        if worker is not None and worker.isRunning():
            worker.quit()
        super().closeEvent(event)
