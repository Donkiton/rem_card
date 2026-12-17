from rem_card.ui.styles.theme_runtime import set_widget_style
import inspect
from collections import OrderedDict
from rem_card.ui.shared.custom_message_box import CustomMessageBox
from rem_card.ui.shared.clinical_write_dialog import show_clinical_write_failure, show_detached_clinical_write_failure
from datetime import datetime, timedelta
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QHBoxLayout, QLabel, 
                             QPushButton, QScrollArea, QFrame, QLineEdit, QDateTimeEdit, QApplication, QDialog)
from PySide6.QtCore import Qt, Signal, Slot, QTimer
from PySide6.QtGui import QColor
from rem_card.ui.shared.base_sector import BaseSectorWidget
from rem_card.ui.shared.async_call import AsyncCallThread
from rem_card.app.logger import logger
from rem_card.data.dto.remcard_dto import PatientStatus
from rem_card.services.concurrency import DataConflictError, EXPECTED_ABSENT
from rem_card.services.patient_status_service import transfer_error_message
from rem_card.services.shift_service import ShiftService
from rem_card.ui.rem_card_sectors.s_print.movement import movement_comment_text
from rem_card.ui.rem_card_sectors.outcome_dialogs import (
    DEATH_OUTCOME_RECOVERY,
    DeathOutcomeDialog,
    TransferOutcomeDialog,
)
from rem_card.ui.styles.theme import BG_LIGHT, BORDER_COLOR, COLOR_INFO, TEXT_MUTED, TEXT_ON_DARK


OUTCOME_REPORT_DAILY = 101
OUTCOME_REPORT_FULL = 102
OUTCOME_REPORT_SKIP = 103


def _movement_comment_text(status, reason_text):
    status_value = getattr(status, "value", status)
    return movement_comment_text(status_value, reason_text)

class SectorEvents(BaseSectorWidget):
    status_changed = Signal()
    snapshot_ready = Signal(object)
    committed_snapshot_ready = Signal(object)
    SNAPSHOT_CACHE_LIMIT = 10

    def __init__(self, parent=None):
        super().__init__("События", parent)
        self.status_service = None
        self.admission_id = None
        self.shift_date = None
        self.shift_start = None
        self.shift_end = None
        self.user_id = "USER" 
        self.role = "Врач" # По умолчанию
        self._is_editing_time = False # Флаг для блокировки автообновления при редактировании
        self._post_status_context = None
        self._post_status_report = None
        self._displayed_snapshot = None
        self._committed_snapshot_version = 0
        self._outcome_context_worker = None
        self._outcome_context_request = None
        self._current_status = None
        self._status_write_pending = False
        self._write_context_generation = 0
        self._snapshot_cache = OrderedDict()
        self._refresh_generation = 0
        self._refresh_worker = None
        self._refresh_request = None
        self._refresh_pending = False
        self._refresh_closed = False
        self._refresh_retry_count = 0
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.timeout.connect(self._start_snapshot_refresh)
        self._outcome_report_controller = None
        self._outcome_report_controller_service = None

        self.label.hide()
        self.setFrameStyle(BaseSectorWidget.NoFrame)
        set_widget_style(self, "background: transparent;")

        self.init_ui()

    def init_ui(self):
        # Общий контейнер
        self.main_container = QWidget()
        self.main_container.setObjectName("sector_events_main_container")
        self.main_container.setProperty("primaryClinicalSurface", True)
        self.main_layout_v = QVBoxLayout(self.main_container)
        # Отступ 3px сверху и снизу для унификации с другими секторами
        self.main_layout_v.setContentsMargins(0, 3, 0, 5)
        self.main_layout_v.setSpacing(0)
        
        # 1. Шапка
        self.header_lbl = QLabel("События / Перемещения пациента")
        self.header_lbl.setObjectName("sector_header")
        self.header_lbl.setAlignment(Qt.AlignCenter)
        self.header_lbl.setFixedHeight(30)
        self.main_layout_v.addWidget(self.header_lbl)

        # 2. Область контента
        self.content_area = QWidget()
        self.content_area.setObjectName("sector_content_area")
        self.content_layout = QVBoxLayout(self.content_area)
        self.content_layout.setContentsMargins(15, 15, 15, 15)
        self.content_layout.setSpacing(15)
        
        # --- Верхняя панель: Кнопки выбора статуса ---
        buttons_widget = QWidget()
        buttons_layout = QHBoxLayout(buttons_widget)
        buttons_layout.setContentsMargins(0, 0, 0, 0)
        buttons_layout.setSpacing(10)
        
        self.btn_active = self._create_status_btn("В отделении", "#2ecc71", PatientStatus.ACTIVE)
        self.btn_out = self._create_status_btn("Вне отд.", "#f1c40f", PatientStatus.OUT)
        self.btn_or = self._create_status_btn("Операционная", "#e74c3c", PatientStatus.OR)
        self.btn_trans = self._create_status_btn("Переведен", "#34495e", PatientStatus.TRANSFERRED)
        self.btn_dead = self._create_status_btn("Умер", "#2c3e50", PatientStatus.DEAD)
        
        buttons_layout.addWidget(self.btn_active)
        buttons_layout.addWidget(self.btn_out)
        buttons_layout.addWidget(self.btn_or)
        buttons_layout.addWidget(self.btn_trans)
        buttons_layout.addWidget(self.btn_dead)
        
        self.content_layout.addWidget(buttons_widget)
        
        # --- Панель ввода комментария и ОТМЕНА ---
        reason_widget = QWidget()
        reason_layout = QHBoxLayout(reason_widget)
        reason_layout.setContentsMargins(0, 0, 0, 0)
        reason_layout.setSpacing(10)
        
        self.edit_reason_text = QLineEdit()
        self.edit_reason_text.setPlaceholderText("Комментарий к перемещению...")
        set_widget_style(self.edit_reason_text, """
            QLineEdit {
                background-color: white;
                border: 1px solid #bdc3c7;
                border-radius: 4px;
                padding: 5px 10px;
                font-size: 13px;
                color: #2c3e50;
            }
            QLineEdit:focus {
                border: 1.5px solid #9aa3ab;
            }
        """)
        reason_layout.addWidget(self.edit_reason_text)

        # Кнопка ОТМЕНЫ последнего действия
        self.btn_rollback = QPushButton(" Отменить последнее")
        self.btn_rollback.setFixedHeight(30)
        set_widget_style(self.btn_rollback, """
            QPushButton {
                font-weight: bold; font-size: 12px; color: #e74c3c;
                background-color: #fdfdfd; border-radius: 4px; border: 1.5px solid #e74c3c;
                padding: 0 12px;
            }
            QPushButton:hover { background-color: #fff5f5; }
            QPushButton:pressed { background-color: #fceaea; }
            QPushButton:disabled { color: #bdc3c7; border-color: #dcdde1; }
        """)
        self.btn_rollback.clicked.connect(self.on_rollback_clicked)
        reason_layout.addWidget(self.btn_rollback)
        
        self.content_layout.addWidget(reason_widget)
        
        # --- Список истории событий ---
        self.history_area = QScrollArea()
        self.history_area.setWidgetResizable(True)
        self.history_area.setFrameShape(QFrame.NoFrame)
        set_widget_style(self.history_area, "background-color: #fdfdfd; border: 1px solid #dcdde1; border-radius: 4px;")
        
        self.history_list_container = QWidget()
        self.history_list_layout = QVBoxLayout(self.history_list_container)
        self.history_list_layout.setContentsMargins(5, 5, 5, 5)
        self.history_list_layout.setSpacing(5)
        self.history_list_layout.addStretch()
        
        self.history_area.setWidget(self.history_list_container)
        self.content_layout.addWidget(self.history_area, 1) 
        
        self.main_layout_v.addWidget(self.content_area)

        # 3. Футер
        self.bottom_footer = QWidget()
        self.bottom_footer.setObjectName("sector_footer")
        self.bottom_footer.setFixedHeight(15)
        self.main_layout_v.addWidget(self.bottom_footer)

        # Стили
        set_widget_style(self.main_container, """
            QWidget#sector_events_main_container { background-color: transparent !important; }
            QWidget#sector_header {
                font-weight: bold; font-size: 14px; color: #2c3e50 !important; 
                background-color: #e9ecef !important;
                border-top: 1.5px solid #bdc3c7 !important;
                border-left: 1.5px solid #bdc3c7 !important;
                border-right: 1.5px solid #bdc3c7 !important;
                border-bottom: 0.5px solid #bdc3c7 !important;
                border-top-left-radius: 5px !important; border-top-right-radius: 5px !important;
            }
            QWidget#sector_content_area {
                background-color: #f8f9fa !important;
                border-left: 1.5px solid #bdc3c7 !important;
                border-right: 1.5px solid #bdc3c7 !important;
                border-top: none !important; border-bottom: none !important;
            }
            QWidget#sector_footer {
                background-color: #f8f9fa !important;
                border-left: 1.5px solid #bdc3c7 !important;
                border-right: 1.5px solid #bdc3c7 !important;
                border-bottom: 1.5px solid #bdc3c7 !important;
                border-bottom-left-radius: 5px !important; border-bottom-right-radius: 5px !important;
                border-top: none !important;
            }
        """)

        self.set_content(self.main_container)

    def _create_status_btn(self, text, color, status):
        btn = QPushButton(text)
        btn.setCheckable(True)
        btn.setFixedHeight(36)
        set_widget_style(btn, f"""
            QPushButton {{
                font-weight: bold; font-size: 13px; color: white;
                background-color: {color}; border-radius: 5px; border: 1px solid #bdc3c7;
                padding: 0 10px;
            }}
            QPushButton:hover {{ border: 2px solid #2c3e50; }}
            QPushButton:checked {{ background-color: {color}; border: 3px solid #2c3e50; }}
            QPushButton:disabled {{ background-color: #bdc3c7; color: #7f8c8d; }}
        """)
        btn.clicked.connect(lambda: self.on_status_btn_clicked(status))
        return btn

    def _status_buttons(self):
        return [self.btn_active, self.btn_out, self.btn_or, self.btn_trans, self.btn_dead]

    def _restore_status_button_state(self):
        self.btn_active.setChecked(self._current_status == PatientStatus.ACTIVE)
        self.btn_out.setChecked(self._current_status == PatientStatus.OUT)
        self.btn_or.setChecked(self._current_status == PatientStatus.OR)
        self.btn_trans.setChecked(self._current_status == PatientStatus.TRANSFERRED)
        self.btn_dead.setChecked(self._current_status == PatientStatus.DEAD)

    def _set_status_write_pending(self, pending: bool):
        if pending:
            self._invalidate_refresh_context()
            self._snapshot_cache.pop(self._cache_key(), None)
        self._status_write_pending = bool(pending)
        self.content_area.setEnabled(not self._status_write_pending)

    def set_patient(self, admission_id, status_service):
        context_changed = admission_id != self.admission_id or status_service is not self.status_service
        if context_changed:
            self._reset_status_write_context()
            self._invalidate_refresh_context()
            self._displayed_snapshot = None
            self._committed_snapshot_version = 0
            self._clear_post_status_refresh()
        if status_service is not self.status_service:
            self._snapshot_cache.clear()
        self.admission_id = admission_id
        self.status_service = status_service
        if context_changed and not self._get_cached_snapshot():
            self._set_loading_state()
        self.refresh()

    def set_shift_context(self, shift_date, shift_start, shift_end):
        """Устанавливает временные границы для фильтрации событий."""
        context_changed = shift_start != self.shift_start or shift_end != self.shift_end
        if context_changed:
            self._reset_status_write_context()
            self._invalidate_refresh_context()
            self._displayed_snapshot = None
            self._committed_snapshot_version = 0
            self._clear_post_status_refresh()
        self.shift_date = shift_date
        self.shift_start = shift_start
        self.shift_end = shift_end
        if context_changed and not self._get_cached_snapshot():
            self._set_loading_state()
        self.refresh()

    def _should_skip_refresh(self, force=False):
        if not self.admission_id or not self.status_service:
            from rem_card.app.logger import logger
            logger.debug(f"[SectorEvents] Refresh skipped: id={self.admission_id}, service={bool(self.status_service)}")
            return True

        if self._is_editing_time and not force:
            return True

        return self._is_focus_blocking_refresh(force)

    def _is_focus_blocking_refresh(self, force=False):
        focused_widget = QApplication.focusWidget()
        if not focused_widget or force:
            return False
        if self.history_list_container.isAncestorOf(focused_widget):
            return True
        return focused_widget == self.edit_reason_text

    def _belongs_to_late_outcome_extension(self, event) -> bool:
        if not self._is_late_outcome_for_current_card(event):
            return False
        return event.start_time >= self.shift_end

    def _is_late_outcome_for_current_card(self, event) -> bool:
        if event.status not in (PatientStatus.TRANSFERRED, PatientStatus.DEAD):
            return False
        if not self.shift_start or not self.shift_end or event.start_time < self.shift_start:
            return False
        created_at = getattr(event, "created_at", None)
        if created_at is None or created_at < self.shift_end:
            return False
        return event.start_time <= created_at.replace(second=0, microsecond=0) + timedelta(hours=2)

    def _cache_key(self):
        if not self.admission_id:
            return None
        shift_start = self.shift_start.isoformat() if self.shift_start else None
        shift_end = self.shift_end.isoformat() if self.shift_end else None
        return (int(self.admission_id), shift_start, shift_end, str(self.role or ""))

    def _movement_context(self):
        return self.status_service, self._cache_key(), self._write_context_generation

    def _reset_status_write_context(self):
        self._write_context_generation += 1
        self._set_status_write_pending(False)
        self._is_editing_time = False

    def _displayed_current_event(self):
        snapshot = self._displayed_snapshot or {}
        return snapshot.get("current_status")

    @staticmethod
    def _status_event_expectation(event):
        if event is None:
            return EXPECTED_ABSENT, None
        return int(getattr(event, "id", 0) or 0), int(getattr(event, "revision", 0) or 0)

    @staticmethod
    def _visible_rollback_event(snapshot, events):
        latest = snapshot.get("latest_event", events[-1] if events else None)
        return latest if latest in events else None

    def card_snapshot_is_current(self, admission_id, snapshot):
        version = int(snapshot.get("version") or snapshot.get("change_id") or 0)
        return admission_id != self.admission_id or version >= self._committed_snapshot_version

    def _observed_change_id(self):
        getter = getattr(self.status_service, "get_observed_change_state", None)
        if not callable(getter):
            data_service = getattr(self.status_service, "data_service", None)
            getter = getattr(data_service, "get_observed_change_state", None)
        if not callable(getter):
            return None
        try:
            state = getter() or {}
            if not state:
                return None
            return int(state.get("change_id") or 0)
        except Exception:
            return None

    def _get_cached_snapshot(self):
        key = self._cache_key()
        if key is None:
            return None
        snapshot = self._snapshot_cache.get(key)
        if snapshot is not None:
            self._snapshot_cache.move_to_end(key)
        return snapshot

    def _context_is_archive(self):
        return bool(self.shift_start and self.shift_end and self.shift_end < datetime.now())

    def _is_cached_snapshot_current(self, snapshot):
        if bool(snapshot.get("is_archive")) != self._context_is_archive():
            return False
        cached_version = snapshot.get("version") if snapshot else None
        if cached_version is None:
            return False
        current_version = self._observed_change_id()
        return current_version is not None and int(current_version) <= int(cached_version)

    def _store_snapshot(self, snapshot):
        key = self._cache_key()
        if key is None:
            return
        self._snapshot_cache[key] = dict(snapshot)
        self._snapshot_cache.move_to_end(key)
        while len(self._snapshot_cache) > self.SNAPSHOT_CACHE_LIMIT:
            self._snapshot_cache.popitem(last=False)

    def _set_history_placeholder(self, text):
        self._clear_history_rows()
        placeholder = QLabel(text)
        placeholder.setAlignment(Qt.AlignCenter)
        set_widget_style(placeholder, "color: #7f8c8d; padding: 12px; border: none;")
        self.history_list_layout.insertWidget(0, placeholder)

    def _set_loading_state(self, text="Загрузка событий..."):
        self._set_history_placeholder(text)
        self._update_buttons_state(None, is_archive=True)
        self.btn_rollback.setEnabled(False)

    def _clear_history_rows(self):
        while self.history_list_layout.count() > 1:
            item = self.history_list_layout.takeAt(0)
            widget = item.widget()
            if widget:
                widget.deleteLater()

    def _create_reason_edit(self, event):
        reason_edit = QLineEdit(_movement_comment_text(event.status, event.reason_text))
        reason_edit.setPlaceholderText("Комментарий...")
        set_widget_style(reason_edit, "border: 1px solid #dcdde1; border-radius: 2px; padding: 1px 5px;")
        return reason_edit

    def _create_change_handler(self, btn, style):
        def handler():
            self._is_editing_time = True
            set_widget_style(btn, style)
            btn.setToolTip("Нажмите, чтобы сохранить изменения")
        return handler

    def _add_start_time_control(self, layout, event, is_start_outside):
        if is_start_outside:
            dt_start_view = QLabel("...")
            dt_start_view.setFixedWidth(60)
            dt_start_view.setAlignment(Qt.AlignCenter)
            set_widget_style(dt_start_view, "font-weight: bold; color: #7f8c8d;")
            dt_start_view.setToolTip(event.start_time.strftime("%d.%m.%y %H:%M"))
            layout.addWidget(dt_start_view)

            dt_start = QDateTimeEdit(event.start_time)
            dt_start.hide()
            return dt_start

        dt_start = self._create_time_edit(event.start_time)
        layout.addWidget(dt_start)
        return dt_start

    @staticmethod
    def _create_time_edit(value):
        edit = QDateTimeEdit(value)
        edit.setDisplayFormat("HH:mm")
        # Qt 6.12 collapses the styled text area when NoButtons is used.
        edit.setButtonSymbols(QDateTimeEdit.UpDownArrows)
        set_widget_style(edit, """
            QDateTimeEdit { border: none; background: transparent; font-weight: bold; }
            QDateTimeEdit::up-button, QDateTimeEdit::down-button {
                width: 0px; height: 0px; border: 0;
            }
        """)
        edit.setMinimumWidth(max(60, edit.sizeHint().width()))
        return edit

    def _add_time_separator(self, layout):
        sep = QLabel("-")
        sep.setFixedWidth(12)
        sep.setAlignment(Qt.AlignCenter)
        set_widget_style(sep, "border: none; background: transparent;")
        layout.addWidget(sep)

    def _is_start_outside_shift(self, event):
        return self.shift_start and event.start_time < self.shift_start

    def _is_end_outside_shift(self, event):
        if event.end_time:
            return bool(self.shift_end and event.end_time > self.shift_end)
        return bool(self.shift_end and self.shift_end < datetime.now())

    def _add_end_outside_placeholder(self, layout, event):
        dt_end_view = QLabel("...")
        dt_end_view.setFixedWidth(60)
        dt_end_view.setAlignment(Qt.AlignCenter)
        set_widget_style(dt_end_view, "font-weight: bold; color: #7f8c8d;")
        layout.addWidget(dt_end_view)

        dt_end = QDateTimeEdit(event.end_time or self.shift_end)
        dt_end.hide()
        return dt_end

    def _create_button_container(self):
        btn_container = QWidget()
        btn_container.setFixedWidth(30)
        btn_lay = QHBoxLayout(btn_container)
        btn_lay.setContentsMargins(0, 0, 0, 0)
        return btn_container, btn_lay

    def _create_round_save_button(self, saved_style):
        btn = QPushButton("✓")
        btn.setFixedSize(20, 20)
        btn.setToolTip("Данные сохранены")
        set_widget_style(btn, saved_style)
        return btn

    def _should_block_save_button(self, is_start_outside, is_end_outside, is_archive):
        if is_start_outside and is_end_outside:
            return True
        return bool(is_archive and is_end_outside)

    def _disable_save_button(self, btn, tooltip):
        btn.setEnabled(False)
        set_widget_style(btn, "QPushButton { border-radius: 10px; background-color: #bdc3c7; color: white; border: 1px solid #bdc3c7; }")
        btn.setToolTip(tooltip)

    def _add_completed_event_controls(self, layout, event, dt_start, reason_edit, is_start_outside, is_end_outside, is_archive):
        dt_end = self._create_time_edit(event.end_time)
        layout.addWidget(dt_end)

        dt_start.dateTimeChanged.connect(lambda: setattr(self, '_is_editing_time', True))
        dt_end.dateTimeChanged.connect(lambda: setattr(self, '_is_editing_time', True))
        reason_edit.textChanged.connect(lambda: setattr(self, '_is_editing_time', True))

        btn_container, btn_lay = self._create_button_container()
        style_saved = "QPushButton { border-radius: 10px; background-color: #2ecc71; color: white; font-weight: bold; border: 1px solid #2ecc71; }"
        style_changed = "QPushButton { border-radius: 10px; background-color: #f1f2f6; color: #7f8c8d; font-weight: bold; border: 1px solid #bdc3c7; } QPushButton:hover { background-color: #2ecc71; color: white; }"
        btn_save_time = self._create_round_save_button(style_saved)

        change_handler = self._create_change_handler(btn_save_time, style_changed)
        dt_start.dateTimeChanged.connect(change_handler)
        dt_end.dateTimeChanged.connect(change_handler)
        reason_edit.textChanged.connect(change_handler)

        if is_start_outside or is_archive:
            dt_start.setEnabled(False)
        if is_end_outside:
            dt_end.setEnabled(False)
        if self._should_block_save_button(is_start_outside, is_end_outside, is_archive):
            self._disable_save_button(btn_save_time, "Редактирование этого события запрещено")

        btn_save_time.clicked.connect(lambda checked=False, e=event, s=dt_start, ed=dt_end, r=reason_edit: self.on_save_time_clicked(e, s, ed, r))
        btn_lay.addWidget(btn_save_time)
        layout.addWidget(btn_container)

    def _add_open_event_controls(self, layout, event, dt_start, reason_edit, is_archive):
        l_end = QLabel("...")
        l_end.setFixedWidth(60)
        set_widget_style(l_end, "border: none; background: transparent; font-weight: bold;")
        layout.addWidget(l_end)

        btn_container, btn_lay = self._create_button_container()
        style_saved_comm = (
            f"QPushButton {{ border-radius: 10px; background-color: {COLOR_INFO}; color: {TEXT_ON_DARK}; "
            f"font-weight: bold; border: 1px solid {COLOR_INFO}; }}"
        )
        style_changed_comm = (
            f"QPushButton {{ border-radius: 10px; background-color: {BG_LIGHT}; color: {TEXT_MUTED}; "
            f"font-weight: bold; border: 1px solid {BORDER_COLOR}; }} "
            f"QPushButton:hover {{ background-color: {COLOR_INFO}; color: {TEXT_ON_DARK}; }}"
        )
        btn_save_comm = self._create_round_save_button(style_saved_comm)

        change_handler_comm = self._create_change_handler(btn_save_comm, style_changed_comm)
        reason_edit.textChanged.connect(change_handler_comm)

        if is_archive:
            self._disable_save_button(btn_save_comm, "Редактирование архива запрещено")

        btn_save_comm.clicked.connect(lambda checked=False, e=event, s=dt_start, r=reason_edit: self.on_save_time_clicked(e, s, None, r))
        btn_lay.addWidget(btn_save_comm)
        layout.addWidget(btn_container)

    def _add_end_time_controls(self, layout, event, dt_start, reason_edit, is_start_outside, is_end_outside, is_archive):
        if is_end_outside:
            self._add_end_outside_placeholder(layout, event)
            return
        elif event.end_time:
            self._add_completed_event_controls(layout, event, dt_start, reason_edit, is_start_outside, is_end_outside, is_archive)
            return
        else:
            self._add_open_event_controls(layout, event, dt_start, reason_edit, is_archive)
            return

    def _status_badge_values(self, event):
        status_map = {
            PatientStatus.ACTIVE: ("В отделении", "#2ecc71"),
            PatientStatus.OUT: ("Вне отд.", "#f39c12"),
            PatientStatus.OR: ("Операционная", "#e74c3c"),
            PatientStatus.CPR: ("СЛР", "#8e44ad"),
            PatientStatus.TRANSFERRED: ("Переведен", "#968c8c"),
            PatientStatus.DEAD: ("Умер", "#968c8c")
        }
        return status_map.get(event.status, (event.status.value, "grey"))

    def _add_status_badge(self, layout, event):
        s_name, s_color = self._status_badge_values(event)

        s_lbl = QLabel(s_name)
        s_lbl.setFixedWidth(155) # Увеличено на 40% (110 -> 155)
        s_lbl.setAlignment(Qt.AlignCenter)
        set_widget_style(s_lbl, f"\n"
            f"                QLabel {{\n"
            f"                    color: {s_color}; \n"
            f"                    font-weight: bold; \n"
            f"                    border: 1.5px solid {s_color}; \n"
            f"                    border-radius: 4px; \n"
            f"                    background-color: rgba({QColor(s_color).red()}, {QColor(s_color).green()}, {QColor(s_color).blue()}, 25);\n"
            f"                    padding: 2px;\n"
            f"                }}\n"
            f"            ")
        layout.addWidget(s_lbl)

    def _prepare_reason_edit_for_archive(self, reason_edit, is_archive):
        if is_archive:
            reason_edit.setReadOnly(True)
            set_widget_style(reason_edit, "border: none; background: transparent; color: #444;")

    def _creator_display(self, event):
        creator_raw = str(event.created_by or "SYSTEM").upper()
        creator_map = {
            "SYSTEM": "Система",
            "USER": self.role,
            "ADMIN": "Админ"
        }
        return creator_map.get(creator_raw, creator_raw)

    def _add_creator_label(self, layout, event):
        creator = QLabel(f"[{self._creator_display(event)}]")
        set_widget_style(creator, "color: #7f8c8d; font-size: 11px;")
        layout.addWidget(creator)

    def _build_event_row(self, event, is_archive):
        row = QFrame()
        set_widget_style(row, "background-color: #f8f9fa; border: 1px solid #dcdde1; border-radius: 3px; margin: 2px;")
        layout = QHBoxLayout(row)
        layout.setContentsMargins(10, 5, 10, 5)

        reason_edit = self._create_reason_edit(event)
        is_start_outside = self._is_start_outside_shift(event)
        is_end_outside = self._is_end_outside_shift(event)

        dt_start = self._add_start_time_control(layout, event, is_start_outside)
        self._add_time_separator(layout)
        self._add_end_time_controls(layout, event, dt_start, reason_edit, is_start_outside, is_end_outside, is_archive)
        self._add_status_badge(layout, event)
        self._prepare_reason_edit_for_archive(reason_edit, is_archive)
        layout.addWidget(reason_edit, 1)
        self._add_creator_label(layout, event)
        return row

    def _populate_history_rows(self, events, is_archive):
        current_ev = None
        for event in reversed(events):
            if event.end_time is None:
                current_ev = event
            self.history_list_layout.insertWidget(0, self._build_event_row(event, is_archive))
        return current_ev

    def _update_refresh_controls(self, current_ev, events, is_archive, *, snapshot):
        current_status = current_ev.status if current_ev else None
        if not is_archive and snapshot.get("current_status") is not None:
            current_status = snapshot["current_status"].status
        late_allowed = bool(snapshot.get("late_state", {}).get("eligible"))
        self._update_buttons_state(current_status, is_archive, late_allowed=late_allowed)
        can_rollback_late_outcome = bool(
            is_archive and current_ev is not None and late_allowed
            and self._is_late_outcome_for_current_card(current_ev)
        )
        total_events = len(events) if is_archive else snapshot.get("total_events", len(events))
        self.btn_rollback.setEnabled(
            total_events > 1 and not self._status_write_pending
            and self._visible_rollback_event(snapshot, events) is not None
            and (not is_archive or can_rollback_late_outcome)
        )

    def _invalidate_refresh_context(self):
        self._refresh_generation += 1
        self._refresh_pending = False
        self._refresh_retry_count = 0
        self._refresh_timer.stop()

    def refresh(self, force=False):
        if self._refresh_closed or self._should_skip_refresh(force):
            return
        cached = self._get_cached_snapshot()
        if cached and not force and bool(cached.get("is_archive")) == self._context_is_archive():
            self._apply_snapshot(cached)
            if self._is_cached_snapshot_current(cached):
                return
        elif not cached:
            self._set_loading_state()
        # Ordinary navigation can reuse an in-flight request. A data change
        # invalidates it, and a burst of changes schedules just one successor.
        if not force and (self._refresh_pending or (
            self._refresh_request is not None
            and self._refresh_request["generation"] == self._refresh_generation
            and self._request_is_current(self._refresh_request)
        )):
            return
        self._refresh_generation += 1
        self._refresh_pending = True
        self._refresh_retry_count = 0
        self._refresh_timer.start(120)

    def _start_snapshot_refresh(self):
        if self._refresh_closed or not self._refresh_pending or self._refresh_worker is not None:
            return
        if not self.admission_id or self.status_service is None or self._status_write_pending:
            return
        request = {
            "generation": self._refresh_generation, "key": self._cache_key(),
            "service": self.status_service, "admission_id": self.admission_id,
            "shift_start": self.shift_start, "shift_end": self.shift_end,
        }
        self._refresh_pending = False
        self._refresh_request = request
        # Capture only the service and immutable context; the worker never
        # reads QWidget state and can finish safely after widget destruction.
        worker = AsyncCallThread(
            request["service"].get_movement_snapshot,
            request["admission_id"], request["shift_start"], request["shift_end"],
        )
        self._refresh_worker = worker
        worker.succeeded.connect(self._on_snapshot_loaded)
        worker.failed.connect(self._on_snapshot_failed)
        worker.finished.connect(self._on_snapshot_finished)
        worker.start()

    def _request_is_current(self, request):
        return bool(
            not self._refresh_closed and request
            and request["generation"] == self._refresh_generation
            and request["key"] == self._cache_key()
            and request["service"] is self.status_service
        )

    @Slot(object)
    def _on_snapshot_loaded(self, snapshot):
        if not self._request_is_current(self._refresh_request):
            return
        if bool(snapshot.get("is_archive")) != self._context_is_archive():
            self.refresh(force=True)
            return
        self._store_snapshot(snapshot)
        self._refresh_retry_count = 0
        post_write = self._post_status_context == self._movement_context()
        if post_write:
            self._committed_snapshot_version = int(snapshot.get("version") or 0)
        # Do not replace an editor that the clinician started using during IO.
        if not self._is_editing_time and not self._status_write_pending and not self._is_focus_blocking_refresh():
            self._apply_snapshot(snapshot)
            self.snapshot_ready.emit(snapshot)
        elif post_write:
            self.snapshot_ready.emit(snapshot)
        if post_write:
            self.committed_snapshot_ready.emit(snapshot)
            self._finish_post_status_refresh()

    @Slot(object)
    def _on_snapshot_failed(self, exc):
        if not self._request_is_current(self._refresh_request):
            return
        self._refresh_retry_count += 1
        logger.warning("[MovementSync] snapshot load failed retry=%s: %s", self._refresh_retry_count, exc)
        if not self._get_cached_snapshot():
            self._set_loading_state("Не удалось обновить события. Повторяем загрузку...")
        self._refresh_pending = True
        if self._post_status_context == self._movement_context():
            self._finish_post_status_refresh()

    @Slot()
    def _on_snapshot_finished(self):
        self._refresh_worker = None
        self._refresh_request = None
        if self._refresh_pending and not self._refresh_closed:
            self._refresh_timer.start(30000 if self._refresh_retry_count > 2 else 120)

    def closeEvent(self, event):
        self._refresh_closed = True
        self._reset_status_write_context()
        self._invalidate_refresh_context()
        super().closeEvent(event)

    def showEvent(self, event):
        if self._refresh_closed:
            self._refresh_closed = False
            self.refresh(force=True)
        super().showEvent(event)

    def _apply_snapshot(self, snapshot):
        self._displayed_snapshot = snapshot
        events = list(snapshot.get("events") or [])
        is_archive = bool(snapshot.get("is_archive"))
        self._clear_history_rows()
        current_ev = self._populate_history_rows(events, is_archive)
        self._update_refresh_controls(current_ev, events, is_archive, snapshot=snapshot)

    def _schedule_post_status_refresh(self, *, report_time=None):
        self._post_status_context = self._movement_context()
        self._post_status_report = report_time
        self._is_editing_time = False
        self.content_area.setEnabled(False)
        self.refresh(force=True)

    def _clear_post_status_refresh(self):
        if self._post_status_context is not None and not self._status_write_pending:
            self.content_area.setEnabled(True)
        self._post_status_context = None
        self._post_status_report = None

    def _finish_post_status_refresh(self):
        report_time = self._post_status_report
        self._clear_post_status_refresh()
        self.status_changed.emit()
        if report_time is not None:
            self._show_outcome_report_reminder(report_time)

    def _update_buttons_state(self, current_status, is_archive=False, *, late_allowed=False):
        self._current_status = current_status
        self._restore_status_button_state()
        
        is_final = current_status in (PatientStatus.TRANSFERRED, PatientStatus.DEAD)
        can_edit = not is_final and not is_archive
        late_outcome_allowed = bool(
            is_archive
            and not is_final
            and late_allowed
        )

        for btn in self._status_buttons():
            btn.setEnabled(can_edit and not self._status_write_pending)
        for btn in (self.btn_trans, self.btn_dead):
            btn.setEnabled(
                (can_edit or late_outcome_allowed)
                and not self._status_write_pending
            )

    @staticmethod
    def _status_label(status: PatientStatus) -> str:
        return {
            PatientStatus.ACTIVE: "В отделении",
            PatientStatus.OUT: "Вне отделения",
            PatientStatus.OR: "Операционная",
            PatientStatus.TRANSFERRED: "Переведён",
            PatientStatus.DEAD: "Умер",
        }.get(status, str(getattr(status, "value", status)))

    def _handle_already_current_status(self, status: PatientStatus) -> None:
        self._set_status_write_pending(False)
        self.refresh(force=True)
        CustomMessageBox.information(
            self,
            "Движение уже обновлено",
            f"Пациент уже имеет статус «{self._status_label(status)}». "
            "Данные вкладки движения обновлены.",
        )

    def on_status_btn_clicked(self, status):
        if not self.admission_id or not self.status_service:
            return
        if self._status_write_pending:
            self._restore_status_button_state()
            return
        self._restore_status_button_state()
        if self._displayed_snapshot is None:
            self.refresh(force=True)
            return
        
        r_text = self.edit_reason_text.text()

        if status in (PatientStatus.TRANSFERRED, PatientStatus.DEAD):
            self._handle_structured_outcome(status, r_text)
            return

        current_event = self._displayed_current_event()
        expected_active_event_id, expected_active_revision = self._status_event_expectation(current_event)
        if current_event is not None and current_event.status == status:
            self._handle_already_current_status(status)
            return

        if hasattr(self.status_service, "enqueue_change_status"):
            context = self._movement_context()
            admission_id = self.admission_id
            self._set_status_write_pending(True)

            def on_success(result):
                if context != self._movement_context():
                    return
                self._set_status_write_pending(False)
                if result:
                    self.edit_reason_text.clear()
                    self._schedule_post_status_refresh()
                else:
                    self.refresh(force=True)
                    CustomMessageBox.warning(self, "Ошибка", "Не удалось изменить статус пациента.")

            def on_error(exc):
                if context != self._movement_context():
                    self._show_detached_status_write_failure(exc, "Не удалось изменить статус пациента.", admission_id)
                    return
                self._set_status_write_pending(False)
                self._show_status_write_failure(exc, "Не удалось изменить статус пациента.")

            self.status_service.enqueue_change_status(
                self.admission_id,
                status,
                reason_type=None,
                reason_text=r_text,
                user_id=self.user_id,
                **self._supported_kwargs(
                    self.status_service.enqueue_change_status,
                    {
                        "expected_active_event_id": expected_active_event_id,
                        "expected_active_revision": expected_active_revision,
                        "on_success": on_success,
                        "on_error": on_error,
                    },
                ),
            )
            return

        if self.status_service.change_status(
            self.admission_id,
            status,
            None,
            r_text,
            self.user_id,
            expected_active_event_id=expected_active_event_id,
            expected_active_revision=expected_active_revision,
        ):
            self.edit_reason_text.clear()
            self.refresh(force=True)
            self.status_changed.emit()
        else:
            self.refresh(force=True)

    def _handle_structured_outcome(self, status, base_comment: str):
        if self._outcome_context_worker is not None:
            return
        service, admission_id = self.status_service, self.admission_id
        reference = datetime.now().replace(second=0, microsecond=0)
        shift_start = self.shift_start if self._context_is_archive() else None

        displayed_event = self._displayed_current_event()

        def load_context():
            loader = getattr(service, "load_outcome_form", None)
            if callable(loader):
                return loader(admission_id, shift_start, reference)
            get_context = getattr(service, "get_admission_outcome_context", None)
            get_late_state = getattr(service, "get_late_outcome_card_state", None)
            context = get_context(admission_id) if callable(get_context) else {}
            late_state = (
                get_late_state(admission_id, shift_start, reference_dt=reference)
                if shift_start and callable(get_late_state) else {}
            )
            return dict(context or {}), dict(late_state or {}), displayed_event

        self._outcome_context_request = (self._movement_context(), status, base_comment)
        self._outcome_context_worker = worker = AsyncCallThread(load_context)
        self.content_area.setEnabled(False)
        worker.succeeded.connect(self._on_outcome_context_loaded)
        worker.failed.connect(self._on_outcome_context_failed)
        try:
            worker.start()
        except Exception as exc:
            self._on_outcome_context_failed(exc)

    def _take_outcome_context_request(self):
        request = self._outcome_context_request
        self._outcome_context_request = None
        self._outcome_context_worker = None
        self.content_area.setEnabled(not self._status_write_pending and self._post_status_context is None)
        if request is not None and not self._refresh_closed and request[0] == self._movement_context():
            return request
        return None

    @Slot(object)
    def _on_outcome_context_failed(self, exc):
        if self._take_outcome_context_request() is not None:
            CustomMessageBox.warning(self, "Ошибка", f"Не удалось загрузить данные госпитализации: {exc}")
            self.refresh(force=True)

    @Slot(object)
    def _on_outcome_context_loaded(self, result):
        request = self._take_outcome_context_request()
        if request is None:
            return
        movement_context, status, base_comment = request
        context, late_state, current_event = result
        if self._context_is_archive():
            if not late_state.get("eligible"):
                CustomMessageBox.information(
                    self,
                    "Завершённая карта",
                    "Исход можно добавить только в последнюю созданную карту, если следующая карта ещё не создана.",
                )
                self.refresh(force=True)
                return
            context.update(
                {
                    "late_card_outcome": True,
                    "late_card_shift_start": late_state.get("shift_start"),
                    "late_outcome_reference_datetime": late_state.get("reference_datetime"),
                    "late_outcome_deadline": late_state.get("deadline"),
                }
            )

        dialog_parent = self.window() if self.window() else self
        if status == PatientStatus.TRANSFERRED:
            dialog = TransferOutcomeDialog(context, self.shift_date or datetime.now(), base_comment, dialog_parent)
        else:
            dialog = DeathOutcomeDialog(context, self.shift_date or datetime.now(), base_comment, dialog_parent)

        def submit_payload(payload, outcome_dialog):
            if movement_context != self._movement_context():
                outcome_dialog.reject()
                return None
            admission_id = self.admission_id
            payload = dict(payload or {})
            event_time = payload.get("event_time")
            reason_text = payload.get("reason_text")
            if reason_text is None:
                reason_text = base_comment
            admission_details = payload.get("admission_details") or {}
            is_cpr_recovery = payload.get("record_kind") == DEATH_OUTCOME_RECOVERY
            clinical_time = payload.get("clinical_time")
            recovery_time = payload.get("recovery_time") or event_time
            expected_active_event_id, expected_active_revision = self._status_event_expectation(current_event)
            expected_admission_revision = int(context.get("revision") or 0) if context else None

            def on_success(result):
                if movement_context != self._movement_context():
                    outcome_dialog.reject()
                    return
                self._set_status_write_pending(False)
                outcome_dialog.set_submit_pending(False)
                if result:
                    self.edit_reason_text.clear()
                    outcome_dialog.accept()
                    self._schedule_post_status_refresh(report_time=None if is_cpr_recovery else event_time)
                    return

                self.refresh(force=True)
                if is_cpr_recovery:
                    message = (
                        "Не удалось зафиксировать СЛР. Проверьте время клинической смерти "
                        "и восстановления кровообращения: интервал не должен пересекаться "
                        "с другими случаями СЛР или исходом смерти."
                    )
                else:
                    message = (
                        "Не удалось зафиксировать исход. Проверьте время: оно не должно быть "
                        "раньше начала текущего статуса, последних записей пациента или "
                        "пересекаться со случаем СЛР."
                    )
                CustomMessageBox.warning(outcome_dialog, "Ошибка", message)

            def update_form(fresh):
                nonlocal context, late_state, current_event
                context, late_state, current_event = fresh
                outcome_dialog.admission_context.update(context)

            def on_error(exc):
                action_name = "СЛР" if is_cpr_recovery else "исхода"
                message = f"Не удалось сохранить данные {action_name}."
                if movement_context != self._movement_context():
                    outcome_dialog.reject()
                    self._show_detached_status_write_failure(exc, message, admission_id)
                    return
                if isinstance(exc, DataConflictError) and self._reload_outcome_form(
                    outcome_dialog, movement_context, admission_id, late_state, exc, update_form,
                ):
                    return
                self._set_status_write_pending(False)
                outcome_dialog.set_submit_pending(False)
                if status == PatientStatus.TRANSFERRED and not getattr(exc, "retry_clinical_write", None):
                    message = transfer_error_message(exc)
                self._show_status_write_failure(exc, message, dialog=outcome_dialog)

            self._set_status_write_pending(True)
            outcome_dialog.set_submit_pending(True)
            if is_cpr_recovery:
                if hasattr(self.status_service, "enqueue_record_cpr_recovery"):
                    self.status_service.enqueue_record_cpr_recovery(
                        self.admission_id,
                        clinical_time,
                        recovery_time,
                        reason_text=reason_text,
                        user_id=self.user_id,
                        admission_details=admission_details,
                        **self._supported_kwargs(
                            self.status_service.enqueue_record_cpr_recovery,
                            {
                                "expected_active_event_id": expected_active_event_id,
                                "expected_active_revision": expected_active_revision,
                                "expected_admission_revision": expected_admission_revision,
                                "on_success": on_success,
                                "on_error": on_error,
                            },
                        ),
                    )
                    return None

                try:
                    if not hasattr(self.status_service, "record_cpr_recovery"):
                        raise RuntimeError("Сервис фиксации СЛР недоступен")
                    result = self.status_service.record_cpr_recovery(
                        self.admission_id,
                        clinical_time,
                        recovery_time,
                        reason_text=reason_text,
                        user_id=self.user_id,
                        admission_details=admission_details,
                        expected_active_event_id=expected_active_event_id,
                        expected_active_revision=expected_active_revision,
                        expected_admission_revision=expected_admission_revision,
                    )
                    on_success(result)
                except Exception as exc:
                    on_error(exc)
                return None

            if hasattr(self.status_service, "enqueue_change_status_with_outcome_details"):
                self.status_service.enqueue_change_status_with_outcome_details(
                    self.admission_id,
                    status,
                    event_time,
                    reason_type=None,
                    reason_text=reason_text,
                    user_id=self.user_id,
                    admission_details=admission_details,
                    **self._supported_kwargs(
                        self.status_service.enqueue_change_status_with_outcome_details,
                        {
                            "expected_active_event_id": expected_active_event_id,
                            "expected_active_revision": expected_active_revision,
                            "expected_admission_revision": expected_admission_revision,
                            "late_card_shift_start": late_state.get("shift_start"),
                            "late_outcome_reference_at": late_state.get("reference_datetime"),
                            "on_success": on_success,
                            "on_error": on_error,
                        },
                    ),
                )
                return None

            try:
                if hasattr(self.status_service, "change_status_with_outcome_details"):
                    result = self.status_service.change_status_with_outcome_details(
                        self.admission_id,
                        status,
                        event_time,
                        None,
                        reason_text,
                        self.user_id,
                        admission_details,
                        expected_active_event_id=expected_active_event_id,
                        expected_active_revision=expected_active_revision,
                        expected_admission_revision=expected_admission_revision,
                        late_card_shift_start=late_state.get("shift_start"),
                        late_outcome_reference_at=late_state.get("reference_datetime"),
                    )
                else:
                    result = self.status_service.change_status(
                        self.admission_id,
                        status,
                        None,
                        reason_text,
                        self.user_id,
                        expected_active_event_id=expected_active_event_id,
                        expected_active_revision=expected_active_revision,
                    )
                on_success(result)
            except Exception as exc:
                on_error(exc)
            return None

        dialog.set_submit_handler(submit_payload)
        if dialog.exec() != QDialog.Accepted:
            self.refresh(force=True)

    def _reload_outcome_form(self, dialog, movement_context, admission_id, late_state, error, update_form):
        loader = getattr(self.status_service, "load_outcome_form", None)
        if not callable(loader):
            return False
        discard = getattr(error, "discard_clinical_write", None)
        if callable(discard):
            discard()
        shift_start = late_state.get("shift_start") if self._context_is_archive() else None
        reference = datetime.now().replace(second=0, microsecond=0)
        worker = AsyncCallThread(lambda: loader(admission_id, shift_start, reference, force_central=True))

        def finish():
            if movement_context != self._movement_context() or self._refresh_closed:
                return False
            self._set_status_write_pending(False)
            dialog.set_submit_pending(False)
            return True

        def loaded(fresh):
            if not finish():
                return
            context, fresh_late_state, event = fresh
            if not context or (shift_start is not None and not fresh_late_state.get("eligible")):
                CustomMessageBox.warning(dialog, "Данные изменились", "Исход для этой карты больше недоступен.")
                dialog.reject()
                return
            update_form(fresh)
            status_text = self._status_badge_values(event)[0] if event else "нет активного статуса"
            status_start = f" с {event.start_time:%d.%m.%Y %H:%M}" if event and event.start_time else ""
            CustomMessageBox.warning(
                dialog, "Данные изменились",
                f"Текущий статус пациента: {status_text}{status_start}. "
                "Проверьте введённые данные и подтвердите исход ещё раз.",
            )

        def failed(exc):
            if finish():
                CustomMessageBox.warning(dialog, "Ошибка", f"Не удалось обновить данные госпитализации: {exc}")

        worker.succeeded.connect(loaded)
        worker.failed.connect(failed)
        try:
            worker.start()
        except Exception as exc:
            failed(exc)
        return True

    def _outcome_report_reminder_enabled(self) -> bool:
        try:
            from rem_card.ui.rem_card_sectors.sector_print import PrintConfig

            return bool(PrintConfig().load().get("outcome_report_reminder", False))
        except Exception:
            from rem_card.app.logger import logger

            logger.exception("Не удалось загрузить настройку напоминания о печати отчета при исходе.")
            return False

    def _show_outcome_report_reminder(self, event_time):
        if not self._outcome_report_reminder_enabled():
            return

        result = CustomMessageBox.warning_with_actions(
            self,
            "Печать отчета",
            "Пациенту сохранен финальный исход.\n\nКакой отчет о пребывании пациента в отделении распечатать?",
            [
                ("Отчет за сутки", OUTCOME_REPORT_DAILY),
                ("Отчет за все время пребывания", OUTCOME_REPORT_FULL),
                ("Не печатать отчеты", OUTCOME_REPORT_SKIP),
            ],
        )
        if result == OUTCOME_REPORT_DAILY:
            self._run_outcome_report("daily", event_time)
        elif result == OUTCOME_REPORT_FULL:
            self._run_outcome_report("full", event_time)

    def _ancestor_widgets(self):
        widget = self
        seen = set()
        while widget is not None:
            marker = id(widget)
            if marker in seen:
                break
            seen.add(marker)
            yield widget
            parent_getter = getattr(widget, "parent", None)
            widget = parent_getter() if callable(parent_getter) else None

    def _get_outcome_report_controller(self):
        for widget in self._ancestor_widgets():
            getter = getattr(widget, "_get_report_controller", None)
            if callable(getter):
                return getter()

        for widget in self._ancestor_widgets():
            service = getattr(widget, "remcard_service", None) or getattr(widget, "service", None)
            if service is None:
                continue
            if (
                self._outcome_report_controller is not None
                and self._outcome_report_controller_service is service
            ):
                return self._outcome_report_controller
            from rem_card.ui.shared.report_controller import RemCardReportController

            self._outcome_report_controller = RemCardReportController(service, widget)
            self._outcome_report_controller_service = service
            return self._outcome_report_controller
        return None

    def _run_outcome_report(self, report_kind: str, event_time):
        controller = self._get_outcome_report_controller()
        if controller is None:
            CustomMessageBox.warning(
                self,
                "Печать отчета",
                "Не удалось найти контроллер печати отчетов для текущей карты пациента.",
            )
            return
        if not self.admission_id:
            return
        try:
            admission_id = int(self.admission_id)
            if report_kind == "daily":
                report_date = self.shift_date or event_time or datetime.now()
                controller.run_daily_report(admission_id, report_date)
            elif report_kind == "full":
                controller.run_full_report(admission_id)
        except Exception as exc:
            CustomMessageBox.critical(self, "Ошибка", f"Не удалось запустить печать отчета: {exc}")

    def on_save_time_clicked(self, event_dto, start_edit, end_edit, reason_edit):
        """Обработка сохранения измененного времени и комментария."""
        new_start = start_edit.dateTime().toPython()
        new_end = end_edit.dateTime().toPython() if end_edit else None
        new_reason = reason_edit.text()

        # Редактор HH:mm оставляет старую дату при переходе через полночь.
        # Обе стороны одной границы должны получить одну дату выбранной смены.
        final = self._displayed_current_event()
        has_outcome = self.shift_start and final and final.status.is_outcome()
        if has_outcome and event_dto.id == final.id and new_start != final.start_time:
            new_start = ShiftService.resolve_outcome_datetime(
                start_edit.text(), self.shift_start, reference_dt=final.start_time,
            )
        elif (has_outcome and new_end and event_dto.status != PatientStatus.CPR
              and event_dto.end_time == final.start_time and new_end != final.start_time):
            new_end = ShiftService.resolve_outcome_datetime(
                end_edit.text(), self.shift_start, reference_dt=final.start_time,
            )
        elif new_end and new_end < new_start:
            new_end += timedelta(days=1)
        
        # Минимальная валидация (только если есть время конца)
        if new_end and (new_end - new_start).total_seconds() < 60:
            CustomMessageBox.warning(self, "Внимание", "Длительность события должна быть не менее 60 секунд. Проверьте время начала и окончания.")
            return

        if hasattr(self.status_service, "enqueue_update_event_bounds"):
            context = self._movement_context()
            admission_id = self.admission_id
            self._set_status_write_pending(True)
            expected_revision = int(getattr(event_dto, "revision", 0) or 0)

            def on_success(result):
                if context != self._movement_context():
                    return
                self._set_status_write_pending(False)
                self._is_editing_time = False
                if result:
                    self._schedule_post_status_refresh()
                    return
                self.refresh(force=True)
                CustomMessageBox.warning(self, "Ошибка линейности времени", "Невозможно изменить время: это приведет к наложению событий.\n\nПроверьте линейность движения и пересечения с другими случаями СЛР или исходом смерти.")

            def on_error(exc):
                message = "Не удалось сохранить изменения события."
                if context != self._movement_context():
                    self._show_detached_status_write_failure(exc, message, admission_id)
                    return
                self._set_status_write_pending(False)
                self._is_editing_time = False
                self._show_status_write_failure(exc, message)

            self.status_service.enqueue_update_event_bounds(
                event_dto.id,
                new_start,
                new_end,
                new_reason,
                **self._supported_kwargs(
                    self.status_service.enqueue_update_event_bounds,
                    {
                        "expected_revision": expected_revision,
                        "on_success": on_success,
                        "on_error": on_error,
                    },
                ),
            )
            return

        if self.status_service.update_event_bounds(
            event_dto.id,
            new_start,
            new_end,
            new_reason,
            expected_revision=int(getattr(event_dto, "revision", 0) or 0),
        ):
            self._is_editing_time = False # Снимаем блокировку
            self.refresh(force=True)
            self.status_changed.emit()
        else:
            # Снимаем блокировку, чтобы UI не завис, и обновляем данные обратно из БД
            self._is_editing_time = False 
            self.refresh(force=True)
            
            CustomMessageBox.warning(self, "Ошибка линейности времени", "Невозможно изменить время: это приведет к наложению событий.\n\nПроверьте линейность движения и пересечения с другими случаями СЛР или исходом смерти.")

    def on_rollback_clicked(self):
        if not self.admission_id or not self.status_service or self._displayed_snapshot is None:
            return
        context = self._movement_context()
        current_event = self._displayed_current_event()
        events = self._displayed_snapshot.get("events") or []
        latest_event = self._visible_rollback_event(self._displayed_snapshot, events)
        if latest_event is None:
            return
        expected_active_event_id, expected_active_revision = self._status_event_expectation(current_event)
        expected_latest_event_id, expected_latest_revision = self._status_event_expectation(latest_event)
        expected = {
            "expected_active_event_id": expected_active_event_id,
            "expected_active_revision": expected_active_revision,
            "expected_latest_event_id": expected_latest_event_id,
            "expected_latest_revision": expected_latest_revision,
        }
        status_name = self._status_label(latest_event.status)
        when = latest_event.start_time.strftime("%d.%m.%Y %H:%M")
        reply = self._show_question(f"Отменить изменение статуса «{status_name}» от {when}?")

        if reply == CustomMessageBox.Yes and context == self._movement_context() and not self._status_write_pending:
            if hasattr(self.status_service, "enqueue_rollback_last_status"):
                admission_id = self.admission_id
                self._set_status_write_pending(True)

                def on_success(result):
                    if context != self._movement_context():
                        return
                    self._set_status_write_pending(False)
                    if result:
                        self._schedule_post_status_refresh()
                    else:
                        self.refresh(force=True)
                        CustomMessageBox.warning(self, "Ошибка", "Не удалось отменить перемещение (возможно, это начальный статус).")

                def on_error(exc):
                    if context != self._movement_context():
                        self._show_detached_status_write_failure(
                            exc, "Не удалось отменить изменение статуса.", admission_id,
                        )
                        return
                    self._set_status_write_pending(False)
                    self._show_status_write_failure(exc, "Не удалось отменить изменение статуса.")

                self.status_service.enqueue_rollback_last_status(
                    self.admission_id,
                    **self._supported_kwargs(
                        self.status_service.enqueue_rollback_last_status,
                        {
                            **expected,
                            "on_success": on_success,
                            "on_error": on_error,
                        },
                    ),
                )
                return

            if self.status_service.rollback_last_status(
                self.admission_id,
                **self._supported_kwargs(
                    self.status_service.rollback_last_status,
                    expected,
                ),
            ):
                self.refresh(force=True)
                self.status_changed.emit()
            else:
                CustomMessageBox.warning(self, "Ошибка", "Не удалось отменить перемещение (возможно, это начальный статус).")

    def _show_question(self, text):
        return CustomMessageBox.question(self, "Подтверждение", text)

    @staticmethod
    def _supported_kwargs(func, kwargs: dict):
        clean = {key: value for key, value in kwargs.items() if value is not None}
        try:
            signature = inspect.signature(func)
        except Exception:
            return clean
        if any(param.kind == inspect.Parameter.VAR_KEYWORD for param in signature.parameters.values()):
            return clean
        return {key: value for key, value in clean.items() if key in signature.parameters}

    def set_content(self, widget):
        """Установка виджета в BaseSectorWidget"""
        super().set_content(widget)

    def _show_status_write_failure(self, error, message, *, dialog=None):
        def refresh():
            db = getattr(getattr(self.status_service, "status_dao", None), "db", None)
            prefer_fresh = getattr(db, "prefer_fresh_clinical_reads", None)
            if callable(prefer_fresh):
                prefer_fresh()
            self.refresh(force=True)

        submit_again = getattr(error, "retry_clinical_write", None)

        def retry():
            self._set_status_write_pending(True)
            if dialog is not None:
                dialog.set_submit_pending(True)
            if not submit_again():
                self._set_status_write_pending(False)
                if dialog is not None:
                    dialog.set_submit_pending(False)

        show_clinical_write_failure(
            dialog or self, error, message=message, refresh=refresh,
            retry=retry if callable(submit_again) else None,
            discard=getattr(error, "discard_clinical_write", None),
        )

    def _show_detached_status_write_failure(self, error, message, admission_id):
        if not self._refresh_closed:
            show_detached_clinical_write_failure(self, error, message=message, admission_id=admission_id)
