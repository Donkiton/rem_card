from __future__ import annotations
from rem_card.ui.styles.theme_runtime import set_widget_style

from datetime import datetime
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QDateTime, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFormLayout,
    QFrame,
    QGraphicsDropShadowEffect,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from rem_card.data.dto.procedures_dto import (
    ProcedureDTO,
    ProcedureStatus,
    ProcedureType,
)
from rem_card.services.doctor_list_service import DoctorListStore
from rem_card.services.clinical_write import clinical_write
from rem_card.ui.procedures.cvc_consent_widget import CvcConsentWidget
from rem_card.ui.procedures.cvc_procedure_widget import CvcProcedureWidget
from rem_card.ui.procedures.cvc_removal_widget import CvcRemovalWidget
from rem_card.ui.procedures.lumbar_puncture_consent_widget import LumbarPunctureConsentWidget
from rem_card.ui.procedures.lumbar_puncture_outcome_widget import LumbarPunctureOutcomeWidget
from rem_card.ui.procedures.lumbar_puncture_widget import LumbarPunctureWidget
from rem_card.ui.procedures.procedure_datetime_edit import ProcedureDateTimeEdit
from rem_card.ui.procedures.procedure_styles import (
    PROCEDURE_DIALOG_STYLE,
    apply_procedure_combo_style,
    apply_procedure_datetime_style,
)
from rem_card.ui.procedures.transfusion_widgets import (
    TransfusionConsentWidget,
    TransfusionMedicalWidget,
    TransfusionObservationWidget,
)
from rem_card.ui.procedures.procedure_pdf_worker import ProcedurePdfWorker
from rem_card.ui.shared.custom_message_box import CustomMessageBox
from rem_card.ui.shared.async_call import AsyncCallThread
from rem_card.ui.shared.clinical_write_dialog import (
    refresh_clinical_write_context, show_clinical_write_failure, submit_clinical_write,
)
from rem_card.ui.shared.custom_title_bar import CustomTitleBar
from rem_card.ui.shared.pdf_opener import open_pdf_file
from rem_card.ui.shared.window_state import SavedFramelessDialogMixin


def prepare_procedure_editor(service, admission_id, procedure_id, procedure_type):
    """Только данные. Виджеты создаются после проверки контекста в GUI."""
    if procedure_id:
        bundle = service.get_procedure_bundle(int(procedure_id))
        if not bundle or bundle.procedure.id != procedure_id:
            raise ValueError("Процедура не найдена.")
    elif procedure_type == ProcedureType.CVC.value:
        bundle = service.create_empty_cvc_procedure(admission_id)
    elif procedure_type == ProcedureType.LUMBAR_PUNCTURE.value:
        bundle = service.create_empty_lumbar_puncture_procedure(admission_id)
    elif procedure_type == ProcedureType.TRANSFUSION.value:
        bundle = service.create_empty_transfusion_procedure(admission_id)
    else:
        raise ValueError("Этот тип процедуры пока не реализован.")
    procedure = bundle.procedure
    if procedure.admission_id != admission_id:
        raise ValueError("Процедура относится к другой госпитализации.")
    try:
        doctors = DoctorListStore().load_doctors()
    except Exception:
        doctors = []
    observations = None
    if procedure.procedure_type == ProcedureType.TRANSFUSION.value and procedure.started_at and procedure.finished_at:
        try:
            observations = service.get_transfusion_observation_values(
                admission_id, procedure.started_at, procedure.finished_at,
            )
        except Exception:
            observations = {}
    return bundle, doctors, observations


class ProcedureEditorDialog(SavedFramelessDialogMixin, QDialog):
    def __init__(
        self,
        remcard_service,
        admission_id: int,
        *,
        prepared,
        parent=None,
    ):
        super().__init__(parent)
        self.remcard_service = remcard_service
        self.admission_id = int(admission_id)
        self.bundle, self._doctors, observations = prepared
        self.procedure_id = self.bundle.procedure.id
        self.procedure_type = self.bundle.procedure.procedure_type
        self._write_pending = False
        self._close_after_save = False
        self._syncing_time_bounds = False
        self._pdf_worker = None
        self._bundle_worker = None
        self._print_buttons: list[QPushButton] = []
        self._transfusion_times_user_changed = False

        self.setWindowTitle("Процедура пациента")
        self.setMinimumSize(860, 620)
        self.resize(980, 720)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setWindowFlags(self.windowFlags() | Qt.FramelessWindowHint)
        self.setMouseTracking(True)
        self._init_saved_frameless_dialog("procedures/procedure_editor_geometry", drag_area_height=72)
        self._build_ui()
        self._apply_bundle(observations)
        self._restore_saved_geometry()

    def _build_ui(self):
        set_widget_style(self, PROCEDURE_DIALOG_STYLE)

        root = QVBoxLayout(self)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(0)

        self.main_frame = QFrame(self)
        self.main_frame.setObjectName("ProcedureDialogMainFrame")
        self.main_frame.setMouseTracking(True)

        shadow = QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(30)
        shadow.setColor(QColor(0, 0, 0, 55))
        shadow.setOffset(0, 6)
        self.main_frame.setGraphicsEffect(shadow)
        root.addWidget(self.main_frame)

        content = QVBoxLayout(self.main_frame)
        content.setContentsMargins(0, 0, 0, 0)
        content.setSpacing(8)

        self.title_bar = CustomTitleBar(self)
        self.title_bar.title_label.setText(self._dialog_title())
        self.title_bar.btn_minimize.hide()
        self.title_bar.btn_maximize.hide()
        content.addWidget(self.title_bar)

        body = QWidget()
        body.setObjectName("ProcedureDialogBody")
        body.setAttribute(Qt.WA_StyledBackground, True)
        body.setMouseTracking(True)
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(12, 0, 12, 12)
        body_layout.setSpacing(8)
        content.addWidget(body, 1)

        self.header_label = QLabel()
        self.header_label.setObjectName("procedure_header")
        set_widget_style(self.header_label, """
            QLabel#procedure_header {
                background: #ffffff;
                border: 1.5px solid #bdc3c7;
                border-radius: 5px;
                padding: 8px;
                font-weight: bold;
                color: #243b53;
            }
            """)
        body_layout.addWidget(self.header_label)

        self.tabs = QTabWidget()
        body_layout.addWidget(self.tabs, 1)

        self.general_tab = QWidget()
        self.general_tab.setObjectName("ProcedureTabPage")
        self.general_tab.setAttribute(Qt.WA_StyledBackground, True)
        self._build_general_tab()
        self.tabs.addTab(self.general_tab, "Основные данные")

        self._build_procedure_tabs()

        self.print_tab = QWidget()
        self.print_tab.setObjectName("ProcedureTabPage")
        self.print_tab.setAttribute(Qt.WA_StyledBackground, True)
        self._build_print_tab()
        self.tabs.addTab(self.print_tab, "Печать")

        footer = QHBoxLayout()
        self.status_label = QLabel("")
        self.apply_btn = QPushButton("Применить")
        self.apply_btn.setObjectName("DialogOkBtn")
        self.apply_btn.clicked.connect(self._on_apply_clicked)
        self.save_btn = QPushButton("Сохранить")
        self.save_btn.setObjectName("DialogOkBtn")
        self.save_btn.clicked.connect(self._on_save_clicked)
        self.close_btn = QPushButton("Закрыть")
        self.close_btn.setObjectName("DialogCancelBtn")
        self.close_btn.clicked.connect(self.reject)
        footer.addWidget(self.status_label, 1)
        footer.addWidget(self.apply_btn)
        footer.addWidget(self.save_btn)
        footer.addWidget(self.close_btn)
        body_layout.addLayout(footer)
        if self.transfusion_observation_widget is not None:
            self.finished.connect(self.transfusion_observation_widget.cancel_refresh)
            self.transfusion_observation_widget.loading_changed.connect(self._on_observations_loading)
            self.transfusion_observation_widget.refresh_failed.connect(self._on_observations_failed)
        apply_procedure_combo_style(self)
        apply_procedure_datetime_style(self)

    def _build_procedure_tabs(self):
        self.cvc_widget = None
        self.removal_widget = None
        self.lp_widget = None
        self.lp_outcome_widget = None
        self.transfusion_widget = None
        self.transfusion_observation_widget = None

        if self.procedure_type == ProcedureType.CVC.value:
            self.cvc_widget = CvcProcedureWidget()
            self.tabs.addTab(self.cvc_widget, "Медицинская часть")

            self.consent_widget = CvcConsentWidget()
            self.tabs.addTab(self.consent_widget, "Согласие ЦВК")

            self.removal_widget = CvcRemovalWidget()
            self.tabs.addTab(self.removal_widget, "Удаление/переустановка")
            return

        if self.procedure_type == ProcedureType.LUMBAR_PUNCTURE.value:
            self.lp_widget = LumbarPunctureWidget()
            self.tabs.addTab(self.lp_widget, "Медицинская часть")

            self.consent_widget = LumbarPunctureConsentWidget()
            self.tabs.addTab(self.consent_widget, "Согласие на пункцию")

            self.lp_outcome_widget = LumbarPunctureOutcomeWidget()
            self.tabs.addTab(self.lp_outcome_widget, "Итог")
            return

        if self.procedure_type == ProcedureType.TRANSFUSION.value:
            self.transfusion_widget = TransfusionMedicalWidget()
            self.tabs.addTab(self.transfusion_widget, "Медицинская часть")

            self.transfusion_observation_widget = TransfusionObservationWidget()
            self.tabs.addTab(self.transfusion_observation_widget, "Наблюдение")

            self.consent_widget = TransfusionConsentWidget()
            self.tabs.addTab(self.consent_widget, "Согласие")
            return

        raise ValueError("Этот тип процедуры пока не реализован.")

    def _build_general_tab(self):
        layout = QVBoxLayout(self.general_tab)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(10)

        box = QGroupBox("Общие поля процедуры")
        form = QFormLayout(box)
        self.status_combo = QComboBox()
        if self.procedure_type == ProcedureType.TRANSFUSION.value:
            self.status_combo.addItem("Черновик", ProcedureStatus.DRAFT.value)
            self.status_combo.addItem("В процессе", ProcedureStatus.ACTIVE.value)
            self.status_combo.addItem("Выполнено", ProcedureStatus.COMPLETED.value)
            self.status_combo.setEnabled(False)
        elif self.procedure_type == ProcedureType.LUMBAR_PUNCTURE.value:
            self.status_combo.addItem("Черновик", ProcedureStatus.DRAFT.value)
            self.status_combo.addItem("Выполнено", ProcedureStatus.COMPLETED.value)
        else:
            self.status_combo.addItem("Черновик", ProcedureStatus.DRAFT.value)
            self.status_combo.addItem("Активна", ProcedureStatus.ACTIVE.value)
            self.status_combo.addItem("Переведен с кат.", ProcedureStatus.CATHETER_TRANSFERRED.value)
            self.status_combo.addItem("Умер с кат.", ProcedureStatus.CATHETER_DEAD.value)

        now = datetime.now().replace(second=0, microsecond=0)
        self.request_edit = None
        if self.procedure_type == ProcedureType.TRANSFUSION.value:
            self.request_edit = ProcedureDateTimeEdit()
            self.request_edit.setCalendarPopup(True)
            self.request_edit.setDisplayFormat("dd.MM.yyyy HH:mm")
            self.request_edit.setDateTime(QDateTime(now))
            self.request_edit.dateTimeChanged.connect(self._on_general_time_changed)
        self.start_edit = ProcedureDateTimeEdit()
        self.start_edit.setCalendarPopup(True)
        self.start_edit.setDisplayFormat("dd.MM.yyyy HH:mm")
        self.start_edit.setDateTime(QDateTime(now))
        self.finish_edit = ProcedureDateTimeEdit()
        self.finish_edit.setCalendarPopup(True)
        self.finish_edit.setDisplayFormat("dd.MM.yyyy HH:mm")
        self.finish_edit.setDateTime(QDateTime(now))
        self.duration_label = QLabel("0")
        if self.procedure_type != ProcedureType.LUMBAR_PUNCTURE.value:
            self.start_edit.dateTimeChanged.connect(self._on_general_time_changed)
            self.finish_edit.dateTimeChanged.connect(self._on_general_time_changed)

        self.doctor_combo = QComboBox()
        self.doctor_combo.setEditable(True)
        self._fill_doctors()
        self.notes_edit = QTextEdit()
        self.notes_edit.setFixedHeight(90)
        self.notes_edit.setPlaceholderText("Примечание")

        form.addRow("Статус:", self.status_combo)
        if self.procedure_type == ProcedureType.LUMBAR_PUNCTURE.value:
            form.addRow("Дата/время:", self.start_edit)
        elif self.procedure_type == ProcedureType.TRANSFUSION.value:
            form.addRow("Время подачи заявки:", self.request_edit)
            form.addRow("Начало трансфузии:", self.start_edit)
            form.addRow("Окончание трансфузии:", self.finish_edit)
            form.addRow("Длительность, мин:", self.duration_label)
        else:
            form.addRow("Начало:", self.start_edit)
            form.addRow("Окончание:", self.finish_edit)
            form.addRow("Длительность, мин:", self.duration_label)
        form.addRow("Врач-исполнитель:", self.doctor_combo)
        form.addRow("Примечание:", self.notes_edit)
        layout.addWidget(box)
        layout.addStretch(1)

    def _build_print_tab(self):
        layout = QVBoxLayout(self.print_tab)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(10)
        if self.procedure_type == ProcedureType.LUMBAR_PUNCTURE.value:
            box_title = "Печатные формы люмбальной пункции"
            protocol_title = "Печать протокола люмбальной пункции"
            protocol_kind = "lp_protocol"
            consent_kind = "lp_consent"
            removal_kind = ""
        elif self.procedure_type == ProcedureType.TRANSFUSION.value:
            box_title = "Печатные формы гемотрансфузии"
            protocol_title = "Печать протокола гемотрансфузии"
            protocol_kind = "transfusion_protocol"
            consent_kind = "transfusion_consent"
            removal_kind = ""
        else:
            box_title = "Печатные формы ЦВК"
            protocol_title = "Печать протокола ЦВК"
            protocol_kind = "cvc_protocol"
            consent_kind = "cvc_consent"
            removal_kind = "cvc_removal"

        box = QGroupBox(box_title)
        row = QHBoxLayout(box)
        self.print_protocol_btn = QPushButton(protocol_title)
        self.print_protocol_btn.clicked.connect(lambda: self._print_document(protocol_kind))
        self.print_consent_btn = QPushButton("Печать согласия")
        self.print_consent_btn.clicked.connect(lambda: self._print_document(consent_kind))
        self._print_buttons = [self.print_protocol_btn, self.print_consent_btn]
        row.addWidget(self.print_protocol_btn)
        row.addWidget(self.print_consent_btn)
        if removal_kind:
            self.print_removal_btn = QPushButton("Печать удаления катетера")
            self.print_removal_btn.clicked.connect(lambda: self._print_document(removal_kind))
            self._print_buttons.append(self.print_removal_btn)
            row.addWidget(self.print_removal_btn)
        row.addStretch(1)
        layout.addWidget(box)

        hint = QFrame()
        hint_layout = QVBoxLayout(hint)
        hint_layout.addWidget(QLabel("Печать доступна после первого сохранения процедуры."))
        layout.addWidget(hint)
        layout.addStretch(1)

    def _fill_doctors(self):
        self.doctor_combo.addItem("", "")
        self.doctor_combo.addItems(self._doctors)

    def _dialog_title(self) -> str:
        if self.procedure_type == ProcedureType.LUMBAR_PUNCTURE.value:
            return "Люмбальная пункция"
        if self.procedure_type == ProcedureType.CVC.value:
            return "ЦВК"
        if self.procedure_type == ProcedureType.TRANSFUSION.value:
            return "Гемотрансфузия"
        return "Процедура пациента"

    def _header_title(self) -> str:
        if self.procedure_type == ProcedureType.LUMBAR_PUNCTURE.value:
            return "Люмбальная пункция"
        if self.procedure_type == ProcedureType.CVC.value:
            return "Постановка ЦВК"
        if self.procedure_type == ProcedureType.TRANSFUSION.value:
            return "Гемотрансфузия"
        return "Процедура пациента"

    def _apply_bundle(self, observations=None):
        if not self.bundle:
            return
        procedure = self.bundle.procedure
        snapshot = self.bundle.patient_snapshot
        self._apply_datetime_bounds(snapshot)
        self.header_label.setText(
            f"{self._header_title()}: "
            f"{snapshot.get('full_name') or 'Неизвестно'} | "
            f"ИБ № {snapshot.get('history_number') or ''} | "
            f"возраст {snapshot.get('age') or ''}"
        )
        self._set_combo_data(self.status_combo, self._status_for_ui(procedure.status))
        was_syncing = self._syncing_time_bounds
        self._syncing_time_bounds = True
        try:
            if self.request_edit is not None and self.bundle.transfusion and self.bundle.transfusion.request_at:
                self.request_edit.setDateTime(QDateTime(self.bundle.transfusion.request_at))
            if procedure.started_at:
                self.start_edit.setDateTime(QDateTime(procedure.started_at))
            if procedure.finished_at:
                self.finish_edit.setDateTime(QDateTime(procedure.finished_at))
            self.duration_label.setText(str(procedure.duration_minutes or 0))
        finally:
            self._syncing_time_bounds = was_syncing
        if self.procedure_type not in {ProcedureType.LUMBAR_PUNCTURE.value, ProcedureType.TRANSFUSION.value}:
            self._sync_general_time_bounds()
        if self.procedure_type != ProcedureType.LUMBAR_PUNCTURE.value:
            self._recalculate_duration()
        if procedure.doctor_name_snapshot:
            self.doctor_combo.setEditText(procedure.doctor_name_snapshot)
        self.notes_edit.setPlainText(procedure.notes)
        if self.procedure_type == ProcedureType.CVC.value:
            self.cvc_widget.load(self.bundle.cvc)
            self.consent_widget.load(self.bundle.consent)
            self.removal_widget.load(self.bundle.cvc)
        elif self.procedure_type == ProcedureType.LUMBAR_PUNCTURE.value:
            self.lp_widget.load(self.bundle.lumbar_puncture)
            self.consent_widget.load(self.bundle.consent)
            self.lp_outcome_widget.load(self.bundle.lumbar_puncture)
        elif self.procedure_type == ProcedureType.TRANSFUSION.value:
            self.transfusion_widget.load(self.bundle.transfusion)
            self.consent_widget.load(self.bundle.consent)
            self.transfusion_observation_widget.load_json(
                self.bundle.transfusion.observation_json if self.bundle.transfusion else "{}"
            )
            self._set_transfusion_observation_context()
            self._sync_transfusion_status_display()
            if self._transfusion_times_confirmed():
                if observations is None:
                    self.transfusion_observation_widget.refresh_missing()
                else:
                    self.transfusion_observation_widget.apply_missing(observations)
        self._update_print_enabled()

    def _collect_procedure(self) -> ProcedureDTO:
        if not self.bundle:
            raise ValueError("Данные процедуры не загружены.")
        base = self.bundle.procedure
        doctor_name = self.doctor_combo.currentText().strip()
        times_unconfirmed = (
            base.procedure_type == ProcedureType.TRANSFUSION.value
            and not self._transfusion_times_user_changed
            and not base.started_at
            and not base.finished_at
        )
        started_at = None if times_unconfirmed else self.start_edit.dateTime().toPython()
        if base.procedure_type == ProcedureType.LUMBAR_PUNCTURE.value:
            finished_at = started_at
            duration_minutes = 0
        elif times_unconfirmed:
            finished_at = None
            duration_minutes = None
        else:
            finished_at = self.finish_edit.dateTime().toPython()
            if started_at > finished_at:
                raise ValueError("Начало процедуры не может быть позже окончания.")
            duration_minutes = int(self.duration_label.text() or 0)
        status = str(self.status_combo.currentData() or ProcedureStatus.DRAFT.value)
        if base.procedure_type == ProcedureType.TRANSFUSION.value:
            status = self._resolve_transfusion_status(started_at, finished_at)
        procedure = ProcedureDTO(
            id=base.id,
            patient_id=base.patient_id,
            admission_id=base.admission_id or self.admission_id,
            procedure_type=base.procedure_type,
            status=status,
            created_at=base.created_at,
            updated_at=base.updated_at,
            started_at=started_at,
            finished_at=finished_at,
            duration_minutes=duration_minutes,
            doctor_id=base.doctor_id,
            doctor_name_snapshot=doctor_name,
            department_snapshot=base.department_snapshot,
            patient_snapshot_json=base.patient_snapshot_json,
            diagnosis_snapshot=base.diagnosis_snapshot,
            notes=self.notes_edit.toPlainText().strip(),
            created_by=base.created_by or "doctor",
            updated_by="doctor",
            revision=base.revision,
            is_deleted=base.is_deleted,
        )
        return procedure

    def _status_for_ui(self, status: str) -> str:
        if self.procedure_type == ProcedureType.LUMBAR_PUNCTURE.value and status == ProcedureStatus.ACTIVE.value:
            return ProcedureStatus.COMPLETED.value
        return status

    def _collect_bundle(self):
        procedure = self._collect_procedure()
        if self.procedure_type == ProcedureType.CVC.value:
            cvc = self.cvc_widget.collect(procedure_id=procedure.id or 0, doctor_name=procedure.doctor_name_snapshot)
            self.removal_widget.apply_to(cvc)
            consent = self.consent_widget.collect(
                procedure_id=procedure.id or 0,
                doctor_name=procedure.doctor_name_snapshot,
                diagnosis=procedure.diagnosis_snapshot,
            )
            return procedure, cvc, consent

        if self.procedure_type == ProcedureType.LUMBAR_PUNCTURE.value:
            lumbar_puncture = self.lp_widget.collect(
                procedure_id=procedure.id or 0,
                doctor_name=procedure.doctor_name_snapshot,
            )
            self.lp_outcome_widget.apply_to(lumbar_puncture)
            consent = self.consent_widget.collect(
                procedure_id=procedure.id or 0,
                doctor_name=procedure.doctor_name_snapshot,
                diagnosis=procedure.diagnosis_snapshot,
            )
            return procedure, lumbar_puncture, consent

        if self.procedure_type == ProcedureType.TRANSFUSION.value:
            transfusion = self.transfusion_widget.collect(
                procedure_id=procedure.id or 0,
                doctor_name=procedure.doctor_name_snapshot,
                observation_json=self.transfusion_observation_widget.collect_json(),
            )
            transfusion.request_at = self.request_edit.dateTime().toPython() if self.request_edit is not None else None
            self._validate_transfusion_datetime_values(procedure, transfusion)
            consent = self.consent_widget.collect(
                procedure_id=procedure.id or 0,
                doctor_name=procedure.doctor_name_snapshot,
                diagnosis=procedure.diagnosis_snapshot,
            )
            return procedure, transfusion, consent

        raise ValueError("Этот тип процедуры пока не реализован.")

    def _on_save_clicked(self):
        self._save_procedure(close_after_success=True)

    def _on_apply_clicked(self):
        self._save_procedure(close_after_success=False)

    def _save_procedure(self, *, close_after_success: bool):
        if self._write_pending or self._observations_loading():
            return
        try:
            procedure, cvc, consent = self._collect_bundle()
        except Exception as exc:
            CustomMessageBox.warning(self, "Процедуры", str(exc))
            return

        service = self.remcard_service
        if procedure.procedure_type == ProcedureType.LUMBAR_PUNCTURE.value:
            description = f"procedure_lumbar_puncture_save_ui:{self.admission_id}"
            method = "save_lumbar_puncture_procedure"
        elif procedure.procedure_type == ProcedureType.TRANSFUSION.value:
            description = f"procedure_transfusion_save_ui:{self.admission_id}"
            method = "save_transfusion_procedure"
        else:
            description = f"procedure_cvc_save_ui:{self.admission_id}"
            method = "save_cvc_procedure"
        operation = clinical_write(service, method, procedure, cvc, consent)

        def on_error(error):
            self._close_after_save = False
            self._set_write_pending(False, "Ошибка сохранения.")
            show_clinical_write_failure(
                self, error, message="Не удалось сохранить процедуру.", retry=submit, discard=operation.discard,
                refresh=lambda: refresh_clinical_write_context(service, self._reload_bundle, self.admission_id),
                fallback=self._on_save_error,
            )

        def submit():
            self._close_after_save = bool(close_after_success)
            self._set_write_pending(True, "Сохранение...")
            submit_clinical_write(service, description, operation, self._on_save_success, on_error)

        submit()

    def _on_save_success(self, procedure_id):
        self.procedure_id = int(procedure_id)
        close_after_save = self._close_after_save
        self._close_after_save = False
        if close_after_save:
            self._set_write_pending(False, "Сохранено.")
            self.accept()
        else:
            self._reload_bundle()

    def _reload_bundle(self):
        if self._bundle_worker is not None or not self.procedure_id:
            return
        self._set_write_pending(True, "Обновление данных...")
        worker = AsyncCallThread(
            prepare_procedure_editor, self.remcard_service, self.admission_id, int(self.procedure_id),
            self.procedure_type, parent=self,
        )
        self._bundle_worker = worker
        worker.succeeded.connect(self._apply_reloaded_bundle, Qt.QueuedConnection)
        worker.failed.connect(self._on_bundle_reload_failed, Qt.QueuedConnection)
        worker.finished.connect(self._finish_bundle_reload)
        worker.start()

    def _apply_reloaded_bundle(self, prepared):
        self.bundle, _, observations = prepared
        self._apply_bundle(observations)
        self._set_write_pending(False, "Данные обновлены.")

    def _on_bundle_reload_failed(self, error):
        self._set_write_pending(False, "Не удалось обновить данные.")
        CustomMessageBox.warning(self, "Процедуры", str(error))

    def _finish_bundle_reload(self):
        worker = self._bundle_worker
        self._bundle_worker = None
        if worker is not None:
            worker.deleteLater()

    def _on_save_error(self, exc: Exception):
        self._close_after_save = False
        self._set_write_pending(False, "Ошибка сохранения.")
        CustomMessageBox.warning(self, "Ошибка сохранения процедуры", str(exc))

    def _set_write_pending(self, pending: bool, text: str):
        self._write_pending = bool(pending)
        # «Применить» заменяет форму снимком сохранённой процедуры.
        # Не даём вводить правки, которые этот снимок тут же затрёт.
        if self.transfusion_observation_widget is not None:
            self.tabs.setEnabled(not pending)
        self.status_label.setText(text)
        self._on_observations_loading(self._observations_loading())
        self.close_btn.setEnabled(not pending)

    def _observations_loading(self):
        return self.transfusion_observation_widget is not None and self.transfusion_observation_widget.loading

    def _on_observations_loading(self, loading: bool):
        # Не отправляем неполные наблюдения, пока они загружаются.
        self.apply_btn.setEnabled(not self._write_pending and not loading)
        self.save_btn.setEnabled(not self._write_pending and not loading)
        if not self._write_pending:
            message = "Загрузка показателей наблюдения…"
            if loading:
                self.status_label.setText(message)
            elif self.status_label.text() == message:
                self.status_label.clear()

    def _on_observations_failed(self):
        if not self._write_pending:
            self.status_label.setText("Не удалось загрузить показатели. Обновите их или заполните вручную.")

    def _print_document(self, document_kind: str):
        if not self.procedure_id:
            CustomMessageBox.warning(self, "Печать", "Сначала сохраните процедуру.")
            return
        if self._pdf_worker is not None and self._pdf_worker.isRunning():
            return
        try:
            pdf_path = Path(self.remcard_service.build_procedure_pdf_path(int(self.procedure_id), document_kind))
        except Exception as exc:
            CustomMessageBox.warning(self, "Печать", str(exc))
            return
        self.status_label.setText("Формирование PDF...")
        self._pdf_worker = ProcedurePdfWorker(
            self.remcard_service,
            int(self.procedure_id),
            document_kind,
            pdf_path,
            parent=self,
        )
        self._pdf_worker.completed.connect(self._on_pdf_ready)
        self._pdf_worker.failed.connect(self._on_pdf_error)
        self._pdf_worker.finished.connect(self._clear_pdf_worker)
        self._pdf_worker.start()

    def _on_pdf_ready(self, pdf_path: str):
        self.status_label.setText("PDF сформирован.")
        open_pdf_file(pdf_path, parent=self)

    def _on_pdf_error(self, message: str):
        self.status_label.setText("Ошибка PDF.")
        CustomMessageBox.warning(self, "Печать", message)

    def _clear_pdf_worker(self):
        self._pdf_worker = None

    def _update_print_enabled(self):
        enabled = bool(self.procedure_id)
        for button in self._print_buttons:
            button.setEnabled(enabled)

    def _on_general_time_changed(self):
        sender = self.sender()
        if (
            self.procedure_type == ProcedureType.TRANSFUSION.value
            and not self._syncing_time_bounds
            and (sender is self.start_edit or sender is self.finish_edit)
        ):
            self._transfusion_times_user_changed = True
        if self.procedure_type != ProcedureType.TRANSFUSION.value:
            self._sync_general_time_bounds()
        self._recalculate_duration()
        if self.procedure_type == ProcedureType.TRANSFUSION.value:
            self._set_transfusion_observation_context()
            self._sync_transfusion_status_display()
            if (not self._syncing_time_bounds and self.transfusion_observation_widget is not None
                    and self._transfusion_times_confirmed()):
                self.transfusion_observation_widget.refresh_missing()

    def _sync_general_time_bounds(self):
        if self.procedure_type in {ProcedureType.LUMBAR_PUNCTURE.value, ProcedureType.TRANSFUSION.value} or self._syncing_time_bounds:
            return
        self._syncing_time_bounds = True
        try:
            start = self.start_edit.dateTime()
            finish = self.finish_edit.dateTime()
            sender = self.sender()
            if start > finish:
                if sender is self.finish_edit:
                    self.finish_edit.setDateTime(start)
                    finish = start
                else:
                    self.start_edit.setDateTime(finish)
                    start = finish
            self.start_edit.setMaximumDateTime(finish)
            self.finish_edit.setMinimumDateTime(start)
        finally:
            self._syncing_time_bounds = False

    def _recalculate_duration(self):
        start = self.start_edit.dateTime().toPython()
        finish = self.finish_edit.dateTime().toPython()
        minutes = int(max(0, round((finish - start).total_seconds() / 60.0)))
        self.duration_label.setText(str(minutes))

    def _apply_datetime_bounds(self, snapshot: dict):
        admission_dt = self._parse_snapshot_datetime(snapshot.get("admission_datetime"))
        if admission_dt and self.procedure_type != ProcedureType.TRANSFUSION.value:
            for edit in self.findChildren(ProcedureDateTimeEdit):
                edit.set_minimum_datetime_from_python(admission_dt)

    def _validate_transfusion_datetime_values(self, procedure: ProcedureDTO, transfusion) -> None:
        now = datetime.now().replace(second=59, microsecond=999999)
        request_at = getattr(transfusion, "request_at", None)
        if request_at and request_at > now:
            raise ValueError("Время подачи заявки не может быть в будущем.")

    def _set_transfusion_observation_context(self):
        if self.procedure_type != ProcedureType.TRANSFUSION.value or self.transfusion_observation_widget is None:
            return
        self.transfusion_observation_widget.set_context(
            self.remcard_service,
            self.admission_id,
            self.start_edit.dateTime().toPython(),
            self.finish_edit.dateTime().toPython(),
        )

    def _sync_transfusion_status_display(self):
        if self.procedure_type != ProcedureType.TRANSFUSION.value:
            return
        status = self._resolve_transfusion_status_for_ui()
        self._set_combo_data(self.status_combo, status)

    def _resolve_transfusion_status_for_ui(self) -> str:
        if not self.bundle:
            return ProcedureStatus.DRAFT.value
        base = self.bundle.procedure
        if not self._transfusion_times_user_changed and not base.started_at and not base.finished_at:
            return ProcedureStatus.DRAFT.value
        return self._resolve_transfusion_status(
            self.start_edit.dateTime().toPython(),
            self.finish_edit.dateTime().toPython(),
        )

    def _transfusion_times_confirmed(self) -> bool:
        if self.procedure_type != ProcedureType.TRANSFUSION.value or not self.bundle:
            return False
        base = self.bundle.procedure
        return bool(self._transfusion_times_user_changed or (base.started_at and base.finished_at))

    @staticmethod
    def _resolve_transfusion_status(started_at, finished_at) -> str:
        if not started_at or not finished_at:
            return ProcedureStatus.DRAFT.value
        now = datetime.now().replace(second=0, microsecond=0)
        start = started_at.replace(second=0, microsecond=0)
        finish = finished_at.replace(second=0, microsecond=0)
        if now < start:
            return ProcedureStatus.DRAFT.value
        if now <= finish:
            return ProcedureStatus.ACTIVE.value
        return ProcedureStatus.COMPLETED.value

    @staticmethod
    def _parse_snapshot_datetime(value) -> Optional[datetime]:
        if not value:
            return None
        if isinstance(value, datetime):
            return value
        try:
            return datetime.fromisoformat(str(value).replace(" ", "T"))
        except ValueError:
            return None

    @staticmethod
    def _set_combo_data(combo: QComboBox, value: str):
        idx = combo.findData(value or "")
        if idx >= 0:
            combo.setCurrentIndex(idx)
