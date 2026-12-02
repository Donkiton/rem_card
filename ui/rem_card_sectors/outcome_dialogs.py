from rem_card.ui.styles.theme_runtime import source_style
from rem_card.ui.styles.theme_runtime import themed_qcolor
from rem_card.ui.styles.theme_runtime import set_widget_style
import json
import os
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from PySide6.QtCore import QDate, QLocale, QPoint, QSettings, Qt
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import (
    QApplication,
    QCalendarWidget,
    QComboBox,
    QDateEdit,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    QVBoxLayout,
    QWidget,
)

from rem_card.app.patient_age import format_patient_age, format_patient_age_from_birth_date
from rem_card.app.paths import get_icon_dir
from rem_card.services.shift_service import ShiftService
from rem_card.services.doctor_list_service import DoctorListStore
from rem_card.ui.shared.base_dialog import BaseStyledDialog
from rem_card.ui.shared.custom_message_box import CustomMessageBox
from rem_card.ui.shared.hybrid_shift_time_picker import HybridShiftTimePicker


TRANSFER_DEPARTMENTS = [
    "Терапия",
    "Хирургия",
    "Травматология",
    "Гинекология",
    "Неврология",
    "Кардиология",
    "Инфекционно-педиатрическое",
    "Другое ЛПУ",
]

TRANSFER_LPUS = [
    "ГКБ №2 г. Комсомольск-на-Амуре",
    "ГКБ №7 г. Комсомольск-на-Амуре",
    "Другое ЛПУ",
]

TIME_PICKER_WIDTH = 340
TRANSFER_TIME_SECTION_WIDTH = 374
DEATH_TIME_SECTION_WIDTH = 400
DEATH_WIDE_SECTION_WIDTH = (DEATH_TIME_SECTION_WIDTH * 2) + 14
FORM_FIELD_MAX_WIDTH = 520
PROTOCOL_FIELD_MAX_WIDTH = 680
OUTCOME_COMBO_POPUP_ROW_HEIGHT = 32
OUTCOME_COMBO_MAX_VISIBLE_ITEMS = 12
DEATH_OUTCOME_BIOLOGICAL = "biological_death"
DEATH_OUTCOME_RECOVERY = "cpr_recovery"


def _icon_qss_url(file_name: str) -> str:
    path = os.path.abspath(os.path.join(get_icon_dir(), file_name))
    return path.replace("\\", "/")


OUTCOME_COMBO_ARROW_ICON = _icon_qss_url("combo_arrow_down.svg")
OUTCOME_COMBO_VIEW_STYLE = """
QAbstractItemView {
    background-color: #ffffff;
    color: #172033;
    font-size: 13px;
    border: 1px solid #b9c5d3;
    selection-background-color: #dbeafe;
    selection-color: #172033;
    outline: 0;
}
QAbstractItemView::item {
    background-color: #ffffff;
}
"""


class _OutcomeComboItemDelegate(QStyledItemDelegate):
    def sizeHint(self, option, index):
        size = super().sizeHint(option, index)
        if size.height() < OUTCOME_COMBO_POPUP_ROW_HEIGHT:
            size.setHeight(OUTCOME_COMBO_POPUP_ROW_HEIGHT)
        return size

    def paint(self, painter, option, index):
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        row_rect = opt.rect
        text_rect = row_rect.adjusted(8, 0, -8, 0)

        if opt.state & QStyle.StateFlag.State_Selected:
            painter.fillRect(row_rect, themed_qcolor("#dbeafe", "background"))
        elif opt.state & QStyle.StateFlag.State_MouseOver:
            painter.fillRect(row_rect, themed_qcolor("#eef6ff", "background"))
        else:
            painter.fillRect(row_rect, themed_qcolor("#ffffff", "background"))

        painter.save()
        painter.setFont(opt.font)
        painter.setPen(themed_qcolor("#172033", "text"))
        painter.drawText(text_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, opt.text)
        painter.restore()

DEFAULT_DEATH_PROTOCOL_POSITION = "врач анестезиолог-реаниматолог"
DEFAULT_DEATH_PROTOCOL_WORKPLACE = 'КГБУЗ "Городская больница" им М.И. Шевчук МЗХК'
DEFAULT_DEATH_PROTOCOL_CPR_STOP_REASON = "Неэффективности реанимационных мероприятий в течение 30 минут"

AIRWAY_TEXT = (
    "Интубация трахеи немедленно. Трубка диаметром 7,5. "
    "Дыхание ИВЛ аппаратом, режим: VCV с параметрами Vt (дыхательный объем): "
    "6-7 мл/кг (идеальной массы), RR (частота): 16/мин, FiO2: 1.0 (100%), "
    "PEEP: 2 см H2O, I:E: 1:2."
)

VENTILATION_MODE_LABELS = {
    "CONTROLLED_VCV": "Controlled VCV",
    "CONTROLLED_PCV": "Controlled PCV",
    "SIMV_VC": "SIMV VC",
    "SIMV_PC": "SIMV PC",
    "PSV": "PSV",
    "CPAP": "CPAP",
    "BIPAP": "BIPAP",
    "SPONTANEOUS": "Spontaneous",
}

VENTILATION_PARAMETER_ORDER = ["RR", "TV", "Pinsp", "PEEP", "FiO2", "PS", "Phigh", "Plow", "Thigh", "Tlow"]

CARDIAC_ARREST_TEMPLATES: Dict[str, List[Tuple[str, str]]] = {
    "Асистолия": [
        ("СЛР", "СЛР 100-120 в минуту, цикл 2 мин, минимальные паузы, смена компрессора каждые 2 мин."),
        ("Адреналин", "1 мг в/в как можно раньше, далее каждые 3-5 мин."),
        ("Дыхательные пути", AIRWAY_TEXT),
        ("Контроль ритма", "Оценка ритма каждые 2 мин; дефибрилляция только при переходе в ФЖ/ЖТ без пульса."),
        ("Дополнительно", ""),
    ],
    "ФЖ": [
        ("Дефибрилляция", "Несинхронизированный разряд; сразу возобновить СЛР. Энергия по рекомендациям производителя/максимальная доступная."),
        ("СЛР", "Цикл СЛР 2 мин между оценками ритма, минимизировать паузы до и после разряда."),
        ("Адреналин", "1 мг в/в каждые 3-5 мин после неэффективных начальных разрядов."),
        ("Антиаритмик", "Амиодарон 300 мг в/в болюс, затем 150 мг."),
        ("Дыхательные пути", AIRWAY_TEXT),
        ("Дополнительно", ""),
    ],
    "ЖТ без пульса": [
        ("Дефибрилляция", "Несинхронизированный разряд как для шокового ритма; сразу возобновить СЛР."),
        ("СЛР", "Цикл СЛР 2 мин между оценками ритма, минимизировать паузы."),
        ("Адреналин", "1 мг в/в каждые 3-5 мин после неэффективных начальных разрядов."),
        ("Антиаритмик", "Амиодарон 300 мг в/в болюс, затем 150 мг."),
        ("Дыхательные пути", AIRWAY_TEXT),
        ("Дополнительно", ""),
    ],
    "Электр. диссоциация": [
        ("СЛР", "СЛР 100-120 в минуту, цикл 2 мин, минимальные паузы."),
        ("Адреналин", "1 мг в/в как можно раньше, далее каждые 3-5 мин."),
        ("Дыхательные пути", AIRWAY_TEXT),
        ("Контроль ритма", "Оценка ритма/пульса каждые 2 мин; дефибрилляция только при переходе в ФЖ/ЖТ без пульса."),
        ("Дополнительно", ""),
    ],
}


class _OutcomeDialogBase(BaseStyledDialog):
    SETTINGS_POS_KEY = "outcome_dialog/last_pos"

    def __init__(
        self,
        title: str,
        shift_date: Optional[datetime],
        base_comment: str = "",
        parent=None,
        admission_context: Optional[Dict[str, Any]] = None,
    ):
        super().__init__(title, parent)
        self.shift_date = shift_date or datetime.now()
        self.admission_context = dict(admission_context or {})
        self.base_comment = str(base_comment or "").strip()
        self.result_data: Dict[str, Any] = {}
        self._submit_handler = None
        self._submit_pending = False
        self.content_widget.setObjectName("outcome_content")
        self.content_widget.setAttribute(Qt.WA_StyledBackground, True)
        self.setModal(True)

    def _restore_last_position(self) -> None:
        value = self._settings().value(self.SETTINGS_POS_KEY)
        if not isinstance(value, QPoint):
            return
        screen = QApplication.screenAt(value) or QApplication.primaryScreen()
        if screen is not None and not screen.availableGeometry().contains(value):
            return
        self.move(value)

    def _save_last_position(self) -> None:
        settings = self._settings()
        settings.setValue(self.SETTINGS_POS_KEY, self.pos())
        settings.sync()

    def _settings(self) -> QSettings:
        return QSettings("MyHospital", "RemCard")

    def done(self, result: int) -> None:
        self._save_last_position()
        super().done(result)

    def _content_style_sheet(self) -> str:
        return (
            """
            QFrame#outcome_content {
                background-color: #f8f9fa;
                border-bottom: 1px solid #bdc3c7;
                border-bottom-left-radius: 5px;
                border-bottom-right-radius: 5px;
            }
            QWidget#outcome_scroll_body {
                background: transparent;
            }
            QLabel {
                background: transparent;
                color: #2c3e50;
                font-size: 13px;
            }
            QLabel#section_title {
                font-size: 13px;
                font-weight: bold;
                color: #2c3e50;
            }
            QFrame#outcome_section {
                background-color: #ffffff;
                border: 1.5px solid #bdc3c7;
                border-radius: 5px;
            }
            QLineEdit, QPlainTextEdit {
                background: #ffffff;
                border: 1px solid #ced4da;
                border-radius: 4px;
                padding: 6px;
                color: #2c3e50;
                font-size: 13px;
            }
            QComboBox {
                background-color: #ffffff;
                border: 1px solid #c8d2dc;
                border-radius: 7px;
                padding: 7px 31px 7px 9px;
                min-height: 26px;
                color: #2c3e50;
                font-size: 13px;
            }
            QComboBox::drop-down {
                subcontrol-origin: padding;
                subcontrol-position: top right;
                width: 24px;
                border-left: 1px solid #d7dee8;
                background-color: #f4f7fb;
                border-top-right-radius: 7px;
                border-bottom-right-radius: 7px;
            }
            QComboBox::drop-down:hover {
                background-color: #e8f1fb;
                border-left-color: #7aa6d8;
            }
            QComboBox::down-arrow {
                image: url("__OUTCOME_COMBO_ARROW_ICON__");
                width: 12px;
                height: 12px;
            }
            QLineEdit:focus, QComboBox:focus, QPlainTextEdit:focus {
                border-color: #7aa6d8;
            }
            QPushButton#DialogOkBtn {
                min-width: 110px;
            }
            QPushButton#DialogCancelBtn {
                background: #f8f9fa;
                color: #2c3e50;
                border: 1px solid #bdc3c7;
                border-radius: 4px;
                padding: 6px 12px;
                font-weight: bold;
                min-width: 110px;
            }
            QPushButton#DialogCancelBtn:hover {
                background: #e9ecef;
            }
            QScrollBar:vertical, QScrollBar:horizontal {
                width: 0px;
                height: 0px;
                background: transparent;
            }
            """
            .replace("__OUTCOME_COMBO_ARROW_ICON__", OUTCOME_COMBO_ARROW_ICON)
        )

    def _apply_content_style(self):
        set_widget_style(self.content_widget, self._content_style_sheet())

    def _apply_combo_view_style(self, combo: QComboBox) -> None:
        try:
            view = combo.view()
            set_widget_style(view, OUTCOME_COMBO_VIEW_STYLE)
            view.setItemDelegate(_OutcomeComboItemDelegate(view))
            combo.setMaxVisibleItems(min(max(1, combo.count()), OUTCOME_COMBO_MAX_VISIBLE_ITEMS))
        except Exception:
            pass

    def set_submit_handler(self, handler) -> None:
        self._submit_handler = handler

    def _submit_or_accept(self) -> None:
        handler = self._submit_handler
        if callable(handler):
            result = handler(dict(self.result_data), self)
            if result is True:
                self.accept()
            return
        self.accept()

    def set_submit_pending(self, pending: bool) -> None:
        if pending == self._submit_pending:
            return
        self._submit_pending = pending
        if getattr(self, "ok_btn", None) is not None:
            if pending:
                self._ok_button_text = self.ok_btn.text()
            self.ok_btn.setText("Сохраняем…" if pending else self._ok_button_text)
        for button_name in ("ok_btn", "cancel_btn"):
            button = getattr(self, button_name, None)
            if button is not None:
                button.setEnabled(not pending)

    def reject(self):
        if not self._submit_pending:
            super().reject()

    def closeEvent(self, event):
        if self._submit_pending:
            event.ignore()
            return
        super().closeEvent(event)

    def _section(self, title: str) -> tuple[QFrame, QVBoxLayout]:
        frame = QFrame()
        frame.setObjectName("outcome_section")
        frame.setAttribute(Qt.WA_StyledBackground, True)
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(14, 12, 14, 14)
        layout.setSpacing(8)
        label = QLabel(title)
        label.setObjectName("section_title")
        layout.addWidget(label)
        return frame, layout

    def _buttons(self) -> QHBoxLayout:
        buttons = QHBoxLayout()
        buttons.addStretch()

        self.ok_btn = QPushButton("ОК")
        self.ok_btn.setObjectName("DialogOkBtn")
        self.ok_btn.clicked.connect(self._on_accept)

        self.cancel_btn = QPushButton("Нет")
        self.cancel_btn.setObjectName("DialogCancelBtn")
        self.cancel_btn.clicked.connect(self.reject)

        buttons.addWidget(self.ok_btn)
        buttons.addWidget(self.cancel_btn)
        return buttons

    def _make_time_picker(self) -> HybridShiftTimePicker:
        picker = HybridShiftTimePicker(ShiftService, self.shift_date)
        if self._is_late_card_outcome():
            picker.set_time(datetime.now().strftime("%H:%M"))
        else:
            picker.set_time(ShiftService.now_time(datetime.now(), self.shift_date))
        picker.setFixedWidth(TIME_PICKER_WIDTH)
        picker.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Preferred)
        self._compact_time_picker_buttons(picker)
        return picker

    def _compact_time_picker_buttons(self, picker: HybridShiftTimePicker):
        for button in picker.findChildren(QPushButton):
            object_name = button.objectName()
            if object_name == "hybrid_hour_button":
                button.setFixedSize(36, 27)
            elif object_name == "hybrid_minute_button":
                button.setFixedSize(48, 24)
            elif object_name == "hybrid_quick_button":
                button.setFixedSize(76, 24)
            button.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)

        set_widget_style(picker, source_style(picker)
            + """
            QPushButton#hybrid_quick_button {
                min-width: 76px;
                max-width: 76px;
                min-height: 24px;
                max-height: 24px;
                padding: 0px;
            }
            QPushButton#hybrid_hour_button {
                min-width: 36px;
                max-width: 36px;
                min-height: 27px;
                max-height: 27px;
                padding: 0px;
            }
            QPushButton#hybrid_minute_button {
                min-width: 48px;
                max-width: 48px;
                min-height: 24px;
                max-height: 24px;
                padding: 0px;
            }
            """)

    @staticmethod
    def _parse_context_datetime(value) -> Optional[datetime]:
        if isinstance(value, datetime):
            return value.replace(second=0, microsecond=0)
        if value is None:
            return None
        text = str(value).strip()
        if not text:
            return None
        try:
            raw = text.replace(" ", "T")
            if "." in raw:
                parts = raw.split(".", 1)
                raw = parts[0] + "." + parts[1][:6]
            return datetime.fromisoformat(raw).replace(second=0, microsecond=0)
        except Exception:
            return None

    def _context_datetime(self, *keys: str) -> Optional[datetime]:
        for key in keys:
            value = self._parse_context_datetime(self.admission_context.get(key))
            if value is not None:
                return value
        return None

    def _is_late_card_outcome(self) -> bool:
        return bool(self.admission_context.get("late_card_outcome"))

    def _late_outcome_reference(self) -> Optional[datetime]:
        return self._context_datetime("late_outcome_reference_datetime")

    def _late_outcome_deadline(self) -> Optional[datetime]:
        return self._context_datetime("late_outcome_deadline")

    def _outcome_not_before(self) -> Optional[datetime]:
        values = [
            self._context_datetime("admission_datetime"),
            self._context_datetime("current_status_start_time"),
        ]
        values = [value for value in values if value is not None]
        return max(values) if values else None

    def _resolve_picker_datetime(
        self,
        picker: HybridShiftTimePicker,
        *,
        enforce_latest_activity: bool = True,
    ) -> datetime:
        latest_activity = (
            self._context_datetime("latest_activity_datetime")
            if enforce_latest_activity
            else None
        )
        if self._is_late_card_outcome():
            reference = self._late_outcome_reference() or datetime.now()
            lower_bounds = [
                value
                for value in (
                    self._context_datetime("late_card_shift_start"),
                    self._outcome_not_before(),
                    latest_activity,
                )
                if value is not None
            ]
            return ShiftService.resolve_late_card_outcome_datetime(
                picker.value_str(),
                self.shift_date,
                reference_dt=reference,
                not_before=max(lower_bounds) if lower_bounds else None,
            ).replace(second=0, microsecond=0)
        return ShiftService.resolve_outcome_datetime(
            picker.value_str(),
            self.shift_date,
            reference_dt=datetime.now(),
            not_before=self._outcome_not_before(),
            latest_activity_dt=latest_activity,
        ).replace(second=0, microsecond=0)

    def _validate_late_outcome_deadline(self, outcome_dt: datetime) -> bool:
        if not self._is_late_card_outcome():
            return True
        deadline = self._late_outcome_deadline()
        if deadline is None or outcome_dt <= deadline:
            return True
        CustomMessageBox.warning(
            self,
            "Проверьте время",
            "Для завершённой карты время исхода можно указать не позднее "
            f"{deadline:%d.%m.%Y %H:%M} (не более чем на 2 часа вперёд). "
            "Для более позднего времени создайте новую карту.",
        )
        return False

    def _comment_line(self) -> QLineEdit:
        edit = QLineEdit()
        edit.setPlaceholderText("Комментарий к исходу")
        edit.setText(self.base_comment)
        return edit

    def _on_accept(self):
        raise NotImplementedError


class TransferOutcomeDialog(_OutcomeDialogBase):
    SETTINGS_POS_KEY = "outcome_dialog/transfer_last_pos"

    def __init__(
        self,
        admission_context: Optional[Dict[str, Any]],
        shift_date: Optional[datetime],
        base_comment: str = "",
        parent=None,
    ):
        super().__init__("Перевод пациента", shift_date, base_comment, parent, admission_context)
        self.setFixedWidth(860)
        self._init_ui()

    def _init_ui(self):
        self._apply_content_style()
        self.content_layout.setSpacing(14)

        columns = QHBoxLayout()
        columns.setSpacing(14)

        time_frame, time_layout = self._section("Дата и время перевода")
        time_layout.setAlignment(Qt.AlignTop)
        self.time_picker = HybridShiftTimePicker(ShiftService, self.shift_date, grid_only=True)
        set_widget_style(self.time_picker, source_style(self.time_picker) + """
            QWidget { font-family: "Segoe UI"; }
            QPushButton#hybrid_hour_button,
            QPushButton#hybrid_minute_button {
                font-family: "Segoe UI"; font-size: 14px; font-weight: normal;
            }
            QPushButton#hybrid_hour_button { font-weight: bold; }
            QPushButton#hybrid_hour_button[active="true"] {
                background: #087fff; color: white; border-color: #087fff;
            }
            QPushButton#hybrid_minute_button[active="true"] {
                background: #dbeeff; color: #0066cc; border-color: #087fff;
            }
            QLabel { font-size: 14px; font-weight: bold; }
        """)
        for button in self.time_picker.findChildren(QPushButton):
            button.setFixedHeight(30)
        self.time_picker.set_time(ShiftService.now_time(datetime.now(), self.shift_date))
        self.date_edit = QDateEdit()
        self.date_edit.setDisplayFormat("dd.MM.yyyy")
        self.date_edit.setCalendarPopup(True)
        self.date_edit.setLocale(QLocale(QLocale.Russian, QLocale.Russia))
        calendar = self.date_edit.calendarWidget()
        calendar.setFirstDayOfWeek(Qt.Monday)
        calendar.setVerticalHeaderFormat(QCalendarWidget.NoVerticalHeader)
        calendar.setGridVisible(False)
        from rem_card.ui.procedures.procedure_styles import PROCEDURE_CALENDAR_STYLE
        set_widget_style(calendar, PROCEDURE_CALENDAR_STYLE + """
            QCalendarWidget QWidget { font-family: "Segoe UI"; font-size: 14px; }
            QCalendarWidget QAbstractItemView { selection-background-color: #087fff; selection-color: white; }
        """)
        self.date_edit.setAccessibleName("Дата перевода")
        self.date_edit.setMinimumWidth(150)
        self.card_date_button = QPushButton("По карте")
        self.card_date_button.setToolTip("Определить дату по времени перевода в сутках карты 08:00–08:00")
        self.card_date_button.clicked.connect(self._reset_transfer_date)
        self.now_button = QPushButton("Сейчас")
        self.now_button.setToolTip("Установить текущее время, не меняя дату")
        self.now_button.clicked.connect(self._set_transfer_now)
        for button in (self.card_date_button, self.now_button):
            button.setObjectName("transfer_time_action")
            button.setFixedWidth(106)
            button.setMinimumHeight(30)
        self._reset_transfer_date()

        date_time_form = QGridLayout()
        date_time_form.setHorizontalSpacing(8)
        date_time_form.setVerticalSpacing(8)
        date_label = QLabel("Дата:")
        date_label.setBuddy(self.date_edit)
        time_label = QLabel("Время:")
        time_label.setBuddy(self.time_picker.input)
        self.time_picker.input.setAccessibleName("Время перевода")
        self.time_picker.input.setFixedWidth(90)
        date_time_form.addWidget(date_label, 0, 0)
        date_time_form.addWidget(self.date_edit, 0, 1)
        date_time_form.addWidget(self.card_date_button, 0, 2)
        date_time_form.addWidget(time_label, 1, 0)
        date_time_form.addWidget(self.time_picker.input, 1, 1, Qt.AlignLeft)
        date_time_form.addWidget(self.now_button, 1, 2)
        date_time_form.setColumnStretch(1, 1)
        time_layout.addLayout(date_time_form)
        time_layout.addSpacing(4)
        time_layout.addWidget(self.time_picker)
        columns.addWidget(time_frame, 1)

        target_frame, target_layout = self._section("Куда переведен")
        target_layout.setAlignment(Qt.AlignTop)
        form = QGridLayout()
        form.setHorizontalSpacing(10)
        form.setVerticalSpacing(8)

        self.department_combo = QComboBox()
        self.department_combo.addItems(TRANSFER_DEPARTMENTS)
        self.department_combo.setMaximumWidth(FORM_FIELD_MAX_WIDTH)
        self._apply_combo_view_style(self.department_combo)
        set_widget_style(self.department_combo.view(), OUTCOME_COMBO_VIEW_STYLE +
                         'QAbstractItemView { font-family: "Segoe UI"; font-size: 14px; }')
        profile = str(self.admission_context.get("department_profile") or "").strip()
        if profile:
            idx = self.department_combo.findText(profile)
            if idx >= 0:
                self.department_combo.setCurrentIndex(idx)
        self.department_combo.currentTextChanged.connect(self._sync_lpu_visibility)

        self.lpu_combo = QComboBox()
        self.lpu_combo.addItems(TRANSFER_LPUS)
        self.lpu_combo.setMaximumWidth(FORM_FIELD_MAX_WIDTH)
        self._apply_combo_view_style(self.lpu_combo)
        set_widget_style(self.lpu_combo.view(), OUTCOME_COMBO_VIEW_STYLE +
                         'QAbstractItemView { font-family: "Segoe UI"; font-size: 14px; }')
        self.lpu_combo.currentTextChanged.connect(self._sync_lpu_visibility)

        self.lpu_other = QLineEdit()
        self.lpu_other.setPlaceholderText("Введите название другого ЛПУ")
        self.lpu_other.setMaximumWidth(FORM_FIELD_MAX_WIDTH)

        self.comment_edit = QPlainTextEdit(self.base_comment)
        self.comment_edit.setPlaceholderText("Комментарий к переводу")
        self.comment_edit.setMinimumHeight(72)
        self.comment_edit.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Ignored)
        self.comment_edit.setMaximumWidth(FORM_FIELD_MAX_WIDTH)

        self.lpu_label = QLabel("Название ЛПУ:")
        self.lpu_other_label = QLabel("Уточнение ЛПУ:")

        form.addWidget(QLabel("Отделение / ЛПУ:"), 0, 0)
        form.addWidget(self.department_combo, 1, 0)
        form.addWidget(self.lpu_label, 2, 0)
        form.addWidget(self.lpu_combo, 3, 0)
        form.addWidget(self.lpu_other_label, 4, 0)
        form.addWidget(self.lpu_other, 5, 0)
        form.addWidget(QLabel("Комментарий:"), 6, 0)
        form.addWidget(self.comment_edit, 7, 0)
        form.setRowStretch(7, 1)

        target_layout.addLayout(form)
        columns.addWidget(target_frame, 1)

        self.content_layout.addLayout(columns)
        self.content_layout.addLayout(self._buttons())
        self.ok_btn.setText("Сохранить перевод")
        self.cancel_btn.setText("Отмена")
        set_widget_style(self.content_widget, source_style(self.content_widget) + """
            QWidget { font-family: "Segoe UI"; font-size: 14px; color: #172033; }
            QLabel { font-size: 14px; }
            QLabel#section_title { font-size: 16px; font-weight: bold; }
            QLineEdit, QPlainTextEdit, QComboBox { font-size: 14px; }
            QPushButton#DialogOkBtn, QPushButton#DialogCancelBtn {
                font-size: 14px; font-weight: bold;
            }
            QPushButton#DialogOkBtn { color: #ffffff; }
            QDateEdit {
                background: #ffffff; color: #172033;
                border: 1px solid #ced4da; border-radius: 4px;
                padding: 5px 36px 5px 8px; min-height: 22px; font-size: 11pt;
            }
            QDateEdit::drop-down {
                subcontrol-origin: border; subcontrol-position: top right;
                width: 32px; border-left: 1px solid #ced4da;
                background: #f8f9fa;
                border-top-right-radius: 4px; border-bottom-right-radius: 4px;
            }
            QDateEdit::down-arrow {
                image: url("__TRANSFER_CALENDAR_ICON__"); width: 20px; height: 20px;
            }
            QLineEdit#hybrid_time_input { font-size: 11pt; font-weight: normal; }
            QLineEdit#hybrid_time_input[invalid="true"] {
                border: 2px solid #c0392b; background: #fff5f5;
            }
            QPushButton#transfer_time_action {
                background: #f8f9fa; color: #172033;
                border: 1px solid #bdc3c7; border-radius: 4px;
                font-size: 14px;
            }
            QPushButton#transfer_time_action:hover { background: #e9ecef; }
            QPushButton#transfer_time_action:focus { border-color: #087fff; }
            QPushButton#transfer_time_action:pressed,
            QPushButton#DialogCancelBtn:pressed {
                background: #cbd9e8;
                border: 1px solid #7c94ad;
                border-top-color: #536c86;
                border-left-color: #536c86;
                color: #172033;
            }
            QPushButton#DialogOkBtn:pressed {
                background: #0056b8;
                border: 1px solid #003f88;
                border-top-color: #002e64;
                border-left-color: #002e64;
                color: #ffffff;
            }
        """.replace("__TRANSFER_CALENDAR_ICON__", _icon_qss_url("transfer_calendar.svg")))
        self._sync_lpu_visibility()
        self._restore_last_position()

    def _reset_transfer_date(self):
        if self.time_picker.input.text() != self.time_picker.value_str():
            self.time_picker._commit_input()
        if self.time_picker.input.property("invalid"):
            return
        transfer_dt = ShiftService.resolve_datetime(self.time_picker.value_str(), self.shift_date)
        self.date_edit.setDate(QDate(transfer_dt.year, transfer_dt.month, transfer_dt.day))

    def _set_transfer_now(self):
        self.time_picker.set_time(datetime.now().strftime("%H:%M"))

    def _transfer_datetime(self) -> datetime:
        # Дата выбрана явно: ни время, ни записи пациента не сдвигают её.
        self.date_edit.interpretText()
        if self.time_picker.input.text() != self.time_picker.value_str():
            self.time_picker._commit_input()
        day = self.date_edit.date().toPython()
        hour, minute = map(int, self.time_picker.value_str().split(":"))
        return datetime(day.year, day.month, day.day, hour, minute)

    def _validate_transfer_datetime(self, value: datetime) -> bool:
        if self.time_picker.input.property("invalid"):
            CustomMessageBox.warning(self, "Проверьте время", "Введите время перевода в формате ЧЧ:ММ.")
            return False
        lower_bounds = [
            (self._outcome_not_before(), "поступления или начала текущего статуса"),
            (self._context_datetime("latest_activity_datetime"), "последней фактической записи пациента"),
            (self._context_datetime("late_card_shift_start"), "начала карты"),
        ]
        for lower, description in lower_bounds:
            if lower is not None and value < lower:
                CustomMessageBox.warning(
                    self, "Проверьте дату и время",
                    f"Перевод {value:%d.%m.%Y %H:%M} указан раньше {description} "
                    f"({lower:%d.%m.%Y %H:%M}). Проверьте дату, время и записи пациента.",
                )
                return False
        return self._validate_late_outcome_deadline(value)

    def _sync_lpu_visibility(self):
        is_other_department = self.department_combo.currentText() == "Другое ЛПУ"
        is_other_lpu = is_other_department and self.lpu_combo.currentText() == "Другое ЛПУ"

        self.lpu_label.setVisible(is_other_department)
        self.lpu_combo.setVisible(is_other_department)
        self.lpu_other_label.setVisible(is_other_lpu)
        self.lpu_other.setVisible(is_other_lpu)

    def _on_accept(self):
        department = self.department_combo.currentText().strip()
        lpu = self.lpu_combo.currentText().strip() if department == "Другое ЛПУ" else None
        lpu_other = self.lpu_other.text().strip() if lpu == "Другое ЛПУ" else None

        if not department:
            CustomMessageBox.warning(self, "Ошибка", "Укажите, куда переведен пациент.")
            return
        if department == "Другое ЛПУ" and not lpu:
            CustomMessageBox.warning(self, "Ошибка", "Выберите ЛПУ.")
            return
        if lpu == "Другое ЛПУ" and not lpu_other:
            CustomMessageBox.warning(self, "Ошибка", "Укажите название другого ЛПУ.")
            return

        event_time = self._transfer_datetime()
        if not self._validate_transfer_datetime(event_time):
            return
        destination = department
        if department == "Другое ЛПУ":
            destination = lpu_other or lpu or department

        comment = self.comment_edit.toPlainText().strip()
        reason = f"Куда переведен: {destination}"
        if comment:
            reason += f". Комментарий: {comment}"

        self.result_data = {
            "event_time": event_time,
            "reason_text": reason,
            "admission_details": {
                "transfer_department": department,
                "transfer_lpu": lpu,
                "transfer_lpu_other": lpu_other,
            },
        }
        self._submit_or_accept()


class DeathOutcomeDialog(_OutcomeDialogBase):
    SETTINGS_POS_KEY = "outcome_dialog/death_last_pos"

    def __init__(
        self,
        admission_context: Optional[Dict[str, Any]],
        shift_date: Optional[datetime],
        base_comment: str = "",
        parent=None,
    ):
        super().__init__("Исход: смерть", shift_date, base_comment, parent, admission_context)
        self.airway_text = self._resolve_airway_text()
        self.measure_edits: List[Tuple[str, QPlainTextEdit]] = []
        self.doctor_store = DoctorListStore()
        self.doctor_records = self._load_doctor_records()
        self.doctor_names = [item["full_name"] for item in self.doctor_records]
        self.doctor_positions = {
            item["full_name"].strip().lower(): item.get("position", "")
            for item in self.doctor_records
            if item.get("full_name")
        }
        self._last_auto_comment = ""
        self._comment_manually_changed = False
        self._adjusting_death_times = False
        self._clinical_time_value = ""
        self._biological_time_value = ""
        self._death_interval_minutes = 30
        self.setFixedWidth(874)
        self.setMinimumHeight(720)
        self._init_ui()

    def _init_ui(self):
        self._apply_content_style()
        self.content_layout.setSpacing(12)
        close_btn = getattr(self.title_bar, "btn_close", None)
        if close_btn is not None:
            close_btn.setFocusPolicy(Qt.NoFocus)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setObjectName("outcome_scroll")
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        set_widget_style(scroll, """
            QScrollArea#outcome_scroll {
                border: none;
                background: transparent;
            }
            QScrollArea#outcome_scroll > QWidget {
                background: transparent;
            }
            QScrollBar {
                width: 0px;
                height: 0px;
                background: transparent;
            }
            """)
        set_widget_style(scroll.viewport(), "background: transparent;")

        body = QWidget()
        body.setObjectName("outcome_scroll_body")
        set_widget_style(body, self._content_style_sheet())
        body_layout = QVBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(14)

        time_row = QHBoxLayout()
        time_row.setSpacing(14)
        if self._is_late_card_outcome():
            biological_default_time = (
                self._late_outcome_reference() or datetime.now()
            ).strftime("%H:%M")
        else:
            biological_default_time = ShiftService.now_time(datetime.now(), self.shift_date)
        clinical_default_time = ShiftService.apply_offset(biological_default_time, self.shift_date, -30)

        clinical_frame, clinical_layout = self._section("Клиническая смерть")
        self._make_death_section_expanding(clinical_frame, DEATH_TIME_SECTION_WIDTH)
        self.clinical_time_picker = self._make_time_picker()
        self.clinical_time_picker.set_time(clinical_default_time)
        clinical_layout.addWidget(self.clinical_time_picker, 0, Qt.AlignLeft)
        time_row.addWidget(clinical_frame, 1)

        self.biological_frame, biological_layout = self._section("Биологическая смерть")
        self.biological_title_label = biological_layout.itemAt(0).widget()
        self._make_death_section_expanding(self.biological_frame, DEATH_TIME_SECTION_WIDTH)
        self.biological_time_picker = self._make_time_picker()
        self.biological_time_picker.set_time(biological_default_time)
        self.biological_time_picker.set_offset_handler(self._apply_biological_offset)
        biological_layout.addWidget(self.biological_time_picker, 0, Qt.AlignLeft)
        time_row.addWidget(self.biological_frame, 1)
        body_layout.addLayout(time_row)
        self._clinical_time_value = clinical_default_time
        self._biological_time_value = biological_default_time
        self._death_interval_minutes = max(
            1,
            self._forward_time_difference(clinical_default_time, biological_default_time),
        )
        self.clinical_time_picker.timeChanged.connect(self._on_clinical_time_changed)
        self.biological_time_picker.timeChanged.connect(self._on_biological_time_changed)

        cause_frame, cause_layout = self._section("Причина остановки сердца")
        self._make_death_section_expanding(cause_frame, DEATH_WIDE_SECTION_WIDTH)
        cause_grid = QGridLayout()
        cause_grid.setHorizontalSpacing(10)
        cause_grid.setVerticalSpacing(8)

        self.cause_combo = QComboBox()
        for cause in CARDIAC_ARREST_TEMPLATES:
            self.cause_combo.addItem(cause, cause)
        self.cause_combo.setMaximumWidth(FORM_FIELD_MAX_WIDTH)
        self._apply_combo_view_style(self.cause_combo)
        self.cause_combo.currentIndexChanged.connect(self._rebuild_measures)

        self.outcome_combo = QComboBox()
        self.outcome_combo.addItem("Биологическая смерть", DEATH_OUTCOME_BIOLOGICAL)
        if not self._is_late_card_outcome():
            self.outcome_combo.addItem("Восстановление спонтанной сердечной деятельности", DEATH_OUTCOME_RECOVERY)
        self.outcome_combo.setMaximumWidth(FORM_FIELD_MAX_WIDTH)
        self._apply_combo_view_style(self.outcome_combo)
        self.outcome_combo.currentIndexChanged.connect(self._sync_outcome_mode)

        self.comment_edit = QLineEdit()
        self.comment_edit.setPlaceholderText("Комментарий к причине остановки сердца")
        self.comment_edit.setMaximumWidth(FORM_FIELD_MAX_WIDTH)
        self.comment_edit.textEdited.connect(self._on_comment_edited)

        cause_grid.addWidget(QLabel("Причина:"), 0, 0)
        cause_grid.addWidget(self.cause_combo, 0, 1)
        cause_grid.addWidget(QLabel("Итог:"), 1, 0)
        cause_grid.addWidget(self.outcome_combo, 1, 1)
        cause_grid.addWidget(QLabel("Комментарий:"), 2, 0)
        cause_grid.addWidget(self.comment_edit, 2, 1)
        cause_grid.setColumnStretch(0, 0)
        cause_grid.setColumnStretch(1, 1)
        cause_layout.addLayout(cause_grid)
        body_layout.addWidget(cause_frame)

        self.measures_frame, self.measures_layout = self._section("Мероприятия")
        self._make_death_section_expanding(self.measures_frame, DEATH_WIDE_SECTION_WIDTH)
        body_layout.addWidget(self.measures_frame)
        self._rebuild_measures()

        self.protocol_frame, self.protocol_layout = self._section("Протокол установления смерти человека")
        self._make_death_section_expanding(self.protocol_frame, DEATH_WIDE_SECTION_WIDTH)
        self._build_protocol_fields()
        body_layout.addWidget(self.protocol_frame)

        scroll.setWidget(body)
        self.content_layout.addWidget(scroll, 1)
        self.content_layout.addLayout(self._buttons())
        self._sync_outcome_mode()
        self._restore_last_position()

    def _make_death_section_expanding(self, frame: QFrame, minimum_width: int):
        frame.setMinimumWidth(minimum_width)
        frame.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)

    def _rebuild_measures(self):
        while self.measures_layout.count() > 1:
            item = self.measures_layout.takeAt(1)
            if item.widget():
                item.widget().deleteLater()
            elif item.layout():
                while item.layout().count():
                    sub_item = item.layout().takeAt(0)
                    if sub_item.widget():
                        sub_item.widget().deleteLater()

        self.measure_edits.clear()
        cause = self.cause_combo.currentData() if hasattr(self, "cause_combo") else ""
        template = CARDIAC_ARREST_TEMPLATES.get(cause or "", [])
        self.measures_frame.setVisible(bool(template))
        if not template:
            return

        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)
        for row, (label_text, default_text) in enumerate(template):
            label = QLabel(f"{label_text}:")
            edit = QPlainTextEdit()
            edit.setPlainText(self.airway_text if label_text == "Дыхательные пути" else default_text)
            edit.moveCursor(QTextCursor.Start)
            edit.setMinimumWidth(0)
            edit.setMaximumWidth(680)
            edit.setFixedHeight(56)
            edit.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            edit.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            set_widget_style(edit, "QScrollBar { width: 0px; height: 0px; }")
            grid.addWidget(label, row, 0)
            grid.addWidget(edit, row, 1)
            self.measure_edits.append((label_text, edit))
        self.measures_layout.addLayout(grid)

    def _load_doctor_records(self) -> List[dict[str, str]]:
        try:
            return self.doctor_store.load_doctor_records()
        except Exception:
            return []

    def _patient_name_text(self) -> str:
        name = str(self.admission_context.get("patient_name") or "").strip()
        if name:
            return name
        parts = [
            self.admission_context.get("last_name"),
            self.admission_context.get("first_name"),
            self.admission_context.get("middle_name"),
        ]
        joined = " ".join(str(part or "").strip() for part in parts if str(part or "").strip())
        return joined or str(self.admission_context.get("full_name") or "").strip()

    def _patient_age_text(self) -> str:
        reference_date = (
            self.admission_context.get("death_datetime")
            or self.admission_context.get("transfer_datetime")
            or self.admission_context.get("admission_datetime")
        )
        age_text = format_patient_age_from_birth_date(self.admission_context.get("birth_date"), reference_date)
        if age_text:
            return age_text
        return format_patient_age(
            self.admission_context.get("patient_age"),
            self.admission_context.get("patient_age_unit"),
            self.admission_context.get("patient_months"),
        )

    def _protocol_line(self, text: str = "", *, read_only: bool = False) -> QLineEdit:
        edit = QLineEdit()
        edit.setText(str(text or ""))
        edit.setMaximumWidth(PROTOCOL_FIELD_MAX_WIDTH)
        edit.setReadOnly(read_only)
        return edit

    def _protocol_text(self, text: str = "") -> QPlainTextEdit:
        edit = QPlainTextEdit()
        edit.setPlainText(str(text or ""))
        edit.setMaximumWidth(PROTOCOL_FIELD_MAX_WIDTH)
        edit.setFixedHeight(54)
        edit.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        edit.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        return edit

    def _add_protocol_row(self, grid: QGridLayout, row: int, label_text: str, widget: QWidget):
        label = QLabel(label_text)
        grid.addWidget(label, row, 0, Qt.AlignTop)
        grid.addWidget(widget, row, 1)

    def _build_protocol_fields(self):
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)

        self.protocol_doctor_combo = QComboBox()
        self.protocol_doctor_combo.setEditable(True)
        self.protocol_doctor_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.protocol_doctor_combo.setMaximumWidth(PROTOCOL_FIELD_MAX_WIDTH)
        self.protocol_doctor_combo.addItems(self.doctor_names)
        self._apply_combo_view_style(self.protocol_doctor_combo)
        if self.doctor_names:
            self.protocol_doctor_combo.setCurrentIndex(0)
        else:
            self.protocol_doctor_combo.setEditText("")

        self.protocol_position_edit = self._protocol_line(DEFAULT_DEATH_PROTOCOL_POSITION)
        self.protocol_workplace_edit = self._protocol_line(DEFAULT_DEATH_PROTOCOL_WORKPLACE)
        self.protocol_patient_edit = self._protocol_line(self._patient_name_text())
        self.protocol_gender_edit = self._protocol_line(self.admission_context.get("patient_gender") or "")
        self.protocol_age_edit = self._protocol_line(self._patient_age_text())
        self.protocol_history_edit = self._protocol_line(self.admission_context.get("history_number") or "")
        self.protocol_other_edit = self._protocol_text("")
        self.protocol_cpr_reason_edit = self._protocol_text(DEFAULT_DEATH_PROTOCOL_CPR_STOP_REASON)

        self._add_protocol_row(grid, 0, "Врач:", self.protocol_doctor_combo)
        self._add_protocol_row(grid, 1, "Должность:", self.protocol_position_edit)
        self._add_protocol_row(grid, 2, "Место работы:", self.protocol_workplace_edit)
        self._add_protocol_row(grid, 3, "Пациент:", self.protocol_patient_edit)
        self._add_protocol_row(grid, 4, "Пол:", self.protocol_gender_edit)
        self._add_protocol_row(grid, 5, "Возраст:", self.protocol_age_edit)
        self._add_protocol_row(grid, 6, "Номер истории:", self.protocol_history_edit)
        self._add_protocol_row(grid, 7, "Иное:", self.protocol_other_edit)
        self._add_protocol_row(grid, 8, "СЛР остановлена по причине:", self.protocol_cpr_reason_edit)
        grid.setColumnStretch(0, 0)
        grid.setColumnStretch(1, 1)
        self.protocol_layout.addLayout(grid)
        self.protocol_doctor_combo.currentTextChanged.connect(self._on_protocol_doctor_changed)
        self._on_protocol_doctor_changed(self.protocol_doctor_combo.currentText())

    def _on_protocol_doctor_changed(self, doctor_name: str):
        key = str(doctor_name or "").strip().lower()
        if key not in self.doctor_positions:
            return
        self.protocol_position_edit.setText(self.doctor_positions.get(key) or DEFAULT_DEATH_PROTOCOL_POSITION)

    def _outcome_type(self) -> str:
        if not hasattr(self, "outcome_combo"):
            return DEATH_OUTCOME_BIOLOGICAL
        return str(self.outcome_combo.currentData() or DEATH_OUTCOME_BIOLOGICAL)

    def _is_recovery_outcome(self) -> bool:
        return self._outcome_type() == DEATH_OUTCOME_RECOVERY

    @staticmethod
    def _time_minutes(value: str) -> int:
        hour, minute = map(int, ShiftService.normalize_time(value).split(":"))
        return hour * 60 + minute

    @classmethod
    def _forward_time_difference(cls, start_time: str, end_time: str) -> int:
        return (cls._time_minutes(end_time) - cls._time_minutes(start_time)) % ShiftService.MINUTES_PER_SHIFT

    @classmethod
    def _signed_time_difference(cls, start_time: str, end_time: str) -> int:
        delta = cls._forward_time_difference(start_time, end_time)
        if delta > ShiftService.MINUTES_PER_SHIFT // 2:
            delta -= ShiftService.MINUTES_PER_SHIFT
        return delta

    @classmethod
    def _add_time_minutes(cls, value: str, delta_minutes: int) -> str:
        total_minutes = (cls._time_minutes(value) + int(delta_minutes)) % ShiftService.MINUTES_PER_SHIFT
        hour, minute = divmod(total_minutes, 60)
        return f"{hour:02d}:{minute:02d}"

    def _set_biological_time(self, value: str) -> None:
        if self.biological_time_picker.value_str() == value:
            return
        self._adjusting_death_times = True
        try:
            self.biological_time_picker.set_time(value)
            self._biological_time_value = value
        finally:
            self._adjusting_death_times = False

    def _apply_biological_offset(self, _current_time: str, delta_minutes: int) -> str:
        current_interval = max(1, int(self._death_interval_minutes))
        target_interval = max(
            1,
            min(
                ShiftService.MINUTES_PER_SHIFT - 1,
                current_interval + int(delta_minutes),
            ),
        )
        return self._add_time_minutes(
            self.clinical_time_picker.value_str(),
            target_interval,
        )

    def _on_clinical_time_changed(self, value: str) -> None:
        if self._adjusting_death_times:
            return

        previous_value = self._clinical_time_value or value
        clinical_delta = self._signed_time_difference(previous_value, value)
        target_interval = int(self._death_interval_minutes) - clinical_delta
        self._clinical_time_value = value

        if not 1 <= target_interval < ShiftService.MINUTES_PER_SHIFT:
            target_interval = 1
            self._set_biological_time(self._add_time_minutes(value, target_interval))

        self._death_interval_minutes = target_interval
        self._update_auto_comment()

    def _on_biological_time_changed(self, value: str) -> None:
        if self._adjusting_death_times:
            return

        clinical_time = self.clinical_time_picker.value_str()
        previous_value = self._biological_time_value or value
        biological_delta = self._signed_time_difference(previous_value, value)
        target_interval = int(self._death_interval_minutes) + biological_delta
        self._biological_time_value = value
        if not 1 <= target_interval < ShiftService.MINUTES_PER_SHIFT:
            target_interval = 1
            self._set_biological_time(self._add_time_minutes(clinical_time, target_interval))

        self._death_interval_minutes = target_interval
        self._update_auto_comment()

    def _death_duration_minutes(self) -> int:
        return max(
            1,
            min(
                ShiftService.MINUTES_PER_SHIFT - 1,
                int(self._death_interval_minutes),
            ),
        )

    def _resolve_death_datetimes(self) -> Tuple[datetime, datetime]:
        duration_minutes = self._death_duration_minutes()
        if self._is_late_card_outcome():
            outcome_dt = self._resolve_picker_datetime(self.biological_time_picker)
        else:
            outcome_dt = ShiftService.resolve_outcome_datetime(
                self.biological_time_picker.value_str(),
                self.shift_date,
                reference_dt=datetime.now(),
            ).replace(second=0, microsecond=0)
        clinical_dt = outcome_dt - timedelta(minutes=duration_minutes)
        return clinical_dt, outcome_dt

    def _validate_death_datetimes(self, clinical_dt: datetime, outcome_dt: datetime) -> bool:
        if not self._validate_late_outcome_deadline(outcome_dt):
            return False
        not_before = self._outcome_not_before()
        if not_before is not None and clinical_dt < not_before:
            CustomMessageBox.warning(
                self,
                "Проверьте время",
                "Время клинической смерти не может быть раньше поступления "
                "или начала текущего состояния пациента.",
            )
            return False

        latest_activity = self._context_datetime("latest_activity_datetime")
        if latest_activity is not None and outcome_dt < latest_activity:
            outcome_label = (
                "восстановления кровообращения"
                if self._is_recovery_outcome()
                else "биологической смерти"
            )
            CustomMessageBox.warning(
                self,
                "Проверьте время",
                f"Время {outcome_label} не может быть раньше последней записи пациента "
                f"({latest_activity:%d.%m.%Y %H:%M}).",
            )
            return False
        return True

    def _sync_outcome_mode(self, *_args):
        recovery = self._is_recovery_outcome()
        if hasattr(self, "biological_title_label"):
            self.biological_title_label.setText(
                "Восстановление спонтанной сердечной деятельности"
                if recovery
                else "Биологическая смерть"
            )
        if hasattr(self, "protocol_frame"):
            self.protocol_frame.setVisible(not recovery)
        self._update_auto_comment()

    def _protocol_payload(self, biological_dt: Optional[datetime] = None) -> Dict[str, str]:
        if biological_dt is None:
            _clinical_dt, biological_dt = self._resolve_death_datetimes()
        doctor = self.protocol_doctor_combo.currentText().strip()
        return {
            "doctor": doctor,
            "position": self.protocol_position_edit.text().strip(),
            "workplace": self.protocol_workplace_edit.text().strip(),
            "patient": self.protocol_patient_edit.text().strip(),
            "gender": self.protocol_gender_edit.text().strip(),
            "age": self.protocol_age_edit.text().strip(),
            "history_number": self.protocol_history_edit.text().strip(),
            "other": self.protocol_other_edit.toPlainText().strip(),
            "cpr_stop_reason": self.protocol_cpr_reason_edit.toPlainText().strip(),
            "biological_death_date": biological_dt.strftime("%d.%m.%Y"),
            "biological_death_time": biological_dt.strftime("%H:%M"),
            "signature_doctor": doctor,
        }

    def _resolve_airway_text(self) -> str:
        active_ventilation = self.admission_context.get("active_ventilation")
        if not isinstance(active_ventilation, dict):
            return AIRWAY_TEXT

        mode = str(active_ventilation.get("mode") or "").strip()
        parameters = active_ventilation.get("parameters") or {}
        if isinstance(parameters, str):
            try:
                decoded = json.loads(parameters)
                parameters = decoded if isinstance(decoded, dict) else {}
            except Exception:
                parameters = {}
        if not isinstance(parameters, dict):
            parameters = {}

        parameter_text = self._format_ventilation_parameters(parameters)
        if not mode and not parameter_text:
            return AIRWAY_TEXT

        mode_label = VENTILATION_MODE_LABELS.get(mode, mode)
        parts = ["Пациент находится на ИВЛ."]
        if mode_label:
            parts.append(f"Текущий режим: {mode_label}.")
        if parameter_text:
            parts.append(f"Параметры: {parameter_text}.")
        return " ".join(parts)

    def _format_ventilation_parameters(self, parameters: Dict[str, Any]) -> str:
        filtered_parameters = {key: value for key, value in parameters.items() if str(key).lower() != "flow"}
        ordered_keys = [key for key in VENTILATION_PARAMETER_ORDER if key in filtered_parameters]
        ordered_keys.extend(sorted(key for key in filtered_parameters if key not in ordered_keys))
        formatted = [
            self._format_ventilation_parameter(key, filtered_parameters.get(key))
            for key in ordered_keys
            if filtered_parameters.get(key) is not None and str(filtered_parameters.get(key)).strip() != ""
        ]
        return ", ".join(item for item in formatted if item)

    def _format_ventilation_parameter(self, key: str, value: Any) -> str:
        raw = self._format_parameter_value(value)
        if key == "RR":
            return f"RR (частота): {raw}/мин"
        if key == "TV":
            return f"Vt (дыхательный объем): {raw} мл"
        if key in {"Pinsp", "PEEP", "PS", "Phigh", "Plow"}:
            return f"{key}: {raw} см H2O"
        if key in {"Thigh", "Tlow"}:
            return f"{key}: {raw} сек"
        if key == "FiO2":
            percent = self._format_fio2_percent(value)
            return f"FiO2: {raw}{percent}"
        return f"{key}: {raw}"

    @staticmethod
    def _format_parameter_value(value: Any) -> str:
        try:
            number = float(value)
        except Exception:
            return str(value).strip()
        if number.is_integer():
            return str(int(number))
        return f"{number:g}"

    @staticmethod
    def _format_fio2_percent(value: Any) -> str:
        try:
            number = float(value)
        except Exception:
            return ""
        if 0 < number <= 1:
            return f" ({int(round(number * 100))}%)"
        if 1 < number <= 100:
            return f" ({int(round(number))}%)"
        return ""

    def _on_comment_edited(self, text: str):
        self._comment_manually_changed = text.strip() != self._last_auto_comment.strip()

    @staticmethod
    def _ceil_even_minutes(minutes: int) -> int:
        value = max(0, int(minutes))
        if value % 2:
            value += 1
        return value

    def _auto_comment_text(self) -> str:
        minutes = self._death_duration_minutes()
        if self._is_recovery_outcome():
            rounded_minutes = self._ceil_even_minutes(minutes)
            return (
                f"Спустя {rounded_minutes} минут проведения СЛР, "
                "произошло восстановление спонтанной сердечной деятельности."
            )
        return (
            f"Несмотря на проводимую терапию, спустя {minutes} минут, "
            "зафиксирована биологическая смерть. Реанимационные мероприятия остановлены."
        )

    def _update_auto_comment(self, *_args):
        if not hasattr(self, "comment_edit"):
            return
        current_text = self.comment_edit.text().strip()
        if self._comment_manually_changed and current_text != self._last_auto_comment.strip():
            return

        auto_text = self._auto_comment_text()
        self._last_auto_comment = auto_text
        self.comment_edit.blockSignals(True)
        try:
            self.comment_edit.setText(auto_text)
            self.comment_edit.setCursorPosition(0)
        finally:
            self.comment_edit.blockSignals(False)
        self._comment_manually_changed = False

    def _on_accept(self):
        clinical_dt, outcome_dt = self._resolve_death_datetimes()
        if not self._validate_death_datetimes(clinical_dt, outcome_dt):
            return

        cause = self.cause_combo.currentData()
        if not cause:
            CustomMessageBox.warning(self, "Ошибка", "Выберите причину остановки сердца.")
            return

        empty_measure = next(
            (
                label
                for label, edit in self.measure_edits
                if label != "Дополнительно" and not edit.toPlainText().strip()
            ),
            None,
        )
        if empty_measure:
            CustomMessageBox.warning(self, "Ошибка", f"Заполните поле мероприятия: {empty_measure}.")
            return

        measures = [
            {"name": label, "value": edit.toPlainText().strip()}
            for label, edit in self.measure_edits
            if edit.toPlainText().strip()
        ]
        comment = self.comment_edit.text().strip()
        if self._is_recovery_outcome():
            duration_minutes = self._death_duration_minutes()
            doctor = self.protocol_doctor_combo.currentText().strip() if hasattr(self, "protocol_doctor_combo") else ""
            payload = {
                "outcome_type": DEATH_OUTCOME_RECOVERY,
                "clinical_death_datetime": clinical_dt.isoformat(),
                "recovery_datetime": outcome_dt.isoformat(),
                "cardiac_arrest_cause": cause,
                "measures": measures,
                "comment": comment,
                "cpr_duration_minutes": duration_minutes,
                "doctor": doctor,
            }
            self.result_data = {
                "record_kind": DEATH_OUTCOME_RECOVERY,
                "event_time": outcome_dt,
                "clinical_time": clinical_dt,
                "recovery_time": outcome_dt,
                "reason_text": comment,
                "admission_details": {
                    "clinical_death_datetime": clinical_dt,
                    "cardiac_arrest_cause": cause,
                    "cardiac_arrest_measures_json": json.dumps(payload, ensure_ascii=False),
                },
            }
        else:
            payload = {
                "outcome_type": DEATH_OUTCOME_BIOLOGICAL,
                "clinical_death_datetime": clinical_dt.isoformat(),
                "biological_death_datetime": outcome_dt.isoformat(),
                "cardiac_arrest_cause": cause,
                "measures": measures,
                "comment": comment,
                "death_protocol": self._protocol_payload(outcome_dt),
            }

            self.result_data = {
                "record_kind": DEATH_OUTCOME_BIOLOGICAL,
                "event_time": outcome_dt,
                "reason_text": self.base_comment,
                "admission_details": {
                    "death_datetime": outcome_dt,
                    "clinical_death_datetime": clinical_dt,
                    "cardiac_arrest_cause": cause,
                    "cardiac_arrest_measures_json": json.dumps(payload, ensure_ascii=False),
                },
            }
        self._submit_or_accept()
