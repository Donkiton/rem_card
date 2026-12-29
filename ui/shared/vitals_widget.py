from rem_card.ui.styles.theme_runtime import source_style
from rem_card.ui.styles.theme_runtime import set_widget_style
from datetime import datetime, timedelta
from PySide6.QtWidgets import (QWidget, QVBoxLayout, QGridLayout, QLabel, QApplication,
                             QLineEdit, QPushButton, QHBoxLayout)
from .custom_message_box import CustomMessageBox
from .async_call import AsyncCallThread
from .clinical_write_dialog import refresh_clinical_write_context, show_clinical_write_failure
from PySide6.QtCore import QEvent, QLocale, QSize, Signal, Qt
from PySide6.QtGui import QIntValidator, QDoubleValidator, QIcon
from ...data.dto.remcard_dto import VitalDTO
from rem_card.ui.styles.context_menu_style import install_russian_line_edit_context_menu
from .hybrid_shift_time_picker import HybridShiftTimePicker
from rem_card.services.shift_service import ShiftService
from rem_card.services.clinical_write import clinical_write
from rem_card.services.concurrency import EXPECTED_ABSENT
from rem_card.services.vital_service import CardVitalStatusError


class CommaDotDoubleValidator(QDoubleValidator):
    """Decimal validator that accepts both comma and dot as separators."""

    def validate(self, value, pos):
        normalized = str(value).replace(",", ".")
        state, _, _ = super().validate(normalized, pos)
        return state, value, pos

    def fixup(self, value):
        return str(value).replace(",", ".")


class VitalsWidget(QWidget):
    data_changed = Signal()
    vital_changed = Signal(object)

    @property
    def service(self):
        return self._service

    @service.setter
    def service(self, value):
        if self._service is not value:
            self._service = value
            self._invalidate_context()

    @property
    def admission_id(self):
        return self._admission_id

    @admission_id.setter
    def admission_id(self, value):
        changed = value != getattr(self, "_admission_id", None)
        self._admission_id = value
        if changed:
            self._invalidate_context()

    @property
    def shift_date(self):
        return self._shift_date

    @shift_date.setter
    def shift_date(self, value):
        previous = self._shift_date
        self._shift_date = value
        if previous == value:
            return
        previous_key = self._make_time_context_key(self.admission_id, previous)
        if previous_key != self._make_time_context_key(self.admission_id, value):
            self._invalidate_context()
        elif self._forced_settings is None and previous.date() != value.date():
            # Настройки привязаны к календарной дате, черновик — к смене 08:00–08:00.
            self.mark_dirty()

    def _invalidate_context(self):
        self._context_generation += 1
        if self._forced_settings is None:
            self.mark_dirty()
            self.patient = None
            self._time_manually_edited = False
            for field in (self.sys, self.dia, self.pulse, self.temp, self.spo2, self.rr, self.cvp):
                field.clear()

    def __init__(
        self,
        remcard_service,
        admission_id,
        shift_date: datetime = None,
        parent=None,
        *,
        forced_settings: dict | None = None,
        snapshot_managed: bool = False,
        allow_inactive_status_input: bool = False,
        force_vital_status: bool = False,
        allow_future_input: bool = False,
        future_input_limit_minutes: int | None = 15,
        time_quick_actions=None,
    ):
        super().__init__(parent)
        self._service = remcard_service
        self._admission_id = admission_id
        self._shift_date = shift_date or datetime.now()
        self._context_generation = 0
        self._snapshot_managed = snapshot_managed
        self._context_worker = None
        self._forced_settings = dict(forced_settings or {}) if forced_settings else None
        self._allow_inactive_status_input = bool(allow_inactive_status_input)
        self._force_vital_status = bool(force_vital_status)
        self._allow_future_input = bool(allow_future_input)
        self._future_input_limit_minutes = self._normalize_future_input_limit(future_input_limit_minutes)
        self._time_quick_actions = list(time_quick_actions or [])
        self._time_manually_edited = False
        self._programmatic_time_change = False
        self._time_context_key = self._make_time_context_key(admission_id, self.shift_date)
        self._last_settings = None
        self._cached_settings = None
        self._db_cache_dirty = True
        self._eff_start = None
        self._eff_end = None
        self._has_vitals = False
        self._cached_vitals = None
        self._vitals_snapshot_generation = 0
        self._forced_read_only = False
        self._extra_action_widgets = []
        self._undo_by_context = {}
        self._pending_contexts = set()
        self.layout = QVBoxLayout(self)
        self.layout.setContentsMargins(5, 5, 5, 5)
        self.init_ui()

    def init_ui(self):
        set_widget_style(self, """
            QLabel { font-size: 12.5px; }
            QLineEdit { font-size: 12.5px; height: 19px; }
            QPushButton { font-size: 12.5px; }
        """)
        
        self.time_edit = HybridShiftTimePicker(
            self.service,
            self.shift_date,
            quick_actions=self._time_quick_actions or None,
        )
        
        self.sys = QLineEdit(); self.sys.setPlaceholderText("Сист"); self.sys.setValidator(QIntValidator(0, 300))
        self.dia = QLineEdit(); self.dia.setPlaceholderText("Диаст"); self.dia.setValidator(QIntValidator(0, 300))
        self.pulse = QLineEdit(); self.pulse.setPlaceholderText("Пульс"); self.pulse.setValidator(QIntValidator(0, 300))
        
        self.temp = QLineEdit(); self.temp.setPlaceholderText("36.6")
        temp_validator = CommaDotDoubleValidator(0.0, 45.0, 1)
        temp_validator.setNotation(QDoubleValidator.StandardNotation)
        temp_validator.setLocale(QLocale(QLocale.C))
        self.temp.setValidator(temp_validator)
        
        self.spo2 = QLineEdit(); self.spo2.setPlaceholderText("%"); self.spo2.setValidator(QIntValidator(0, 100))
        self.rr = QLineEdit(); self.rr.setPlaceholderText("в мин"); self.rr.setValidator(QIntValidator(0, 100))
        self.cvp = QLineEdit(); self.cvp.setPlaceholderText("см.вод.ст."); self.cvp.setValidator(QIntValidator(-1, 50))

        for field in [self.time_edit.input, self.sys, self.dia, self.pulse, self.temp, self.spo2, self.rr, self.cvp]:
            install_russian_line_edit_context_menu(field)
        
        self.save_btn = QPushButton(" Добавить")
        import os
        icon_path = os.path.join(os.path.dirname(__file__), "..", "..", "icon", "add_vit.png")
        self.save_btn.setIcon(QIcon(icon_path))
        self.save_btn.setIconSize(QSize(18, 18))
        self.save_btn.setMinimumHeight(32)
        set_widget_style(self.save_btn, """
            QPushButton {
                font-size: 13px; 
                font-weight: bold; 
                padding: 4px 12px; 
                background-color: #ecf0f1; 
                color: #2c3e50; 
                border-radius: 5px; 
                border: 1.5px solid #bdc3c7;
            }
            QPushButton:hover { background-color: #dcdde1; }
            QPushButton:pressed { background-color: #bdc3c7; }
            QPushButton:disabled { background-color: #f1f2f6; color: #a4b0be; border: 1px solid #dcdde1; }
        """)

        self.undo_btn = QPushButton(" Отменить последнее")
        undo_icon_path = os.path.join(os.path.dirname(__file__), "..", "..", "icon", "icon-cancelled.png")
        self.undo_btn.setIcon(QIcon(undo_icon_path))
        self.undo_btn.setIconSize(QSize(18, 18))
        self.undo_btn.setMinimumHeight(32)
        set_widget_style(self.undo_btn, source_style(self.save_btn)) # Тот же стиль
        
        # Настройка нажатия Enter для всех полей ввода.
        for field in [self.sys, self.dia, self.pulse, self.temp, self.spo2, self.rr, self.cvp]:
            field.returnPressed.connect(self.save_btn.animateClick)
        self.sys.installEventFilter(self)

        self.grid_container = QWidget()
        self.grid_layout = QGridLayout(self.grid_container)
        self.grid_layout.setSpacing(4)
        
        self.layout.addWidget(self.grid_container)
        self.layout.addStretch()
        
        self.save_btn.clicked.connect(self.save_data)
        self.undo_btn.clicked.connect(self.undo_last_vital)
        self.time_edit.timeChanged.connect(self.on_time_changed)
        self.time_edit.accepted.connect(lambda _time: self.save_btn.animateClick())
        
        # Первичная проверка состояния кнопки отмены
        self.update_undo_button_state()

    def _current_settings(self) -> dict | None:
        if self._forced_settings is not None:
            return dict(self._forced_settings)
        if not self.service:
            return {'ad': 1, 'pulse': 1, 'temp': 1, 'spo2': 1, 'rr': 0, 'cvp': 0}
        if self._cached_settings is not None:
            return dict(self._cached_settings)
        return None

    @property
    def awaiting_vitals_snapshot(self):
        return self._forced_settings is None and self.service is not None and self._cached_settings is None

    def _request_context(self):
        # Doctor and nurse cards already read all these values in their snapshot worker.
        if self._snapshot_managed or not self.admission_id or self._context_worker is not None:
            return
        service, admission_id, date = self.service, self.admission_id, self.shift_date

        def load():
            return {
                "settings": service.get_vital_settings_cached(admission_id, date),
                "patient": service.get_patient(admission_id),
                "effective_bounds": service.get_effective_bounds(admission_id, date),
                "vitals": service.get_vitals(admission_id, date),
            }

        worker = self._context_worker = AsyncCallThread(load)
        worker.succeeded.connect(self._context_loaded)
        worker.failed.connect(self._context_failed)
        worker.start()

    def _context_loaded(self, snapshot):
        if self._context_worker is not None and self.sender() is self._context_worker:
            self.apply_context_snapshot(**snapshot, has_vitals=bool(snapshot["vitals"]))

    def _context_failed(self, error):
        if self._context_worker is not None and self.sender() is self._context_worker:
            from ...app.logger import logger
            self._context_worker = None
            logger.error("Vitals input snapshot failed: %s", error)

    def eventFilter(self, obj, event):
        if obj is self.sys and event.type() == QEvent.KeyPress:
            if event.key() == Qt.Key_Slash or event.text() == "/":
                if self.dia.isVisible() and self.dia.isEnabled() and not self.dia.isReadOnly():
                    self.dia.setFocus(Qt.TabFocusReason)
                    self.dia.selectAll()
                return True
        return super().eventFilter(obj, event)

    def set_forced_read_only(self, enabled: bool):
        self._forced_read_only = bool(enabled)
        fields = [self.sys, self.dia, self.pulse, self.temp, self.spo2, self.rr, self.cvp]
        for field in fields:
            field.setReadOnly(self._forced_read_only)
        self.time_edit.setReadOnly(self._forced_read_only)
        self.update_undo_button_state()

    def set_extra_action_widgets(self, widgets):
        self._extra_action_widgets = [widget for widget in (widgets or []) if widget is not None]
        self._last_settings = None
        self.build_grid()

    def on_time_changed(self, _new_time):
        if not getattr(self, '_programmatic_time_change', False):
            self._time_manually_edited = True

    @staticmethod
    def _minute_floor(value: datetime) -> datetime:
        return value.replace(second=0, microsecond=0)

    @staticmethod
    def _make_time_context_key(admission_id, shift_date):
        try:
            normalized_admission_id = int(admission_id) if admission_id is not None else None
        except (TypeError, ValueError):
            normalized_admission_id = admission_id
        if isinstance(shift_date, datetime):
            normalized_shift_date = ShiftService.get_day_period(shift_date)[0]
        else:
            normalized_shift_date = shift_date
        return normalized_admission_id, normalized_shift_date

    def _time_context_changed(self) -> bool:
        return self._make_time_context_key(self.admission_id, self.shift_date) != self._time_context_key

    def _set_time_from_service(self, time_value: str):
        self._programmatic_time_change = True
        try:
            self.time_edit.set_time(time_value)
        finally:
            self._programmatic_time_change = False

    @staticmethod
    def _normalize_future_input_limit(value) -> int | None:
        if value is None:
            return None
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            return 15

    def _future_input_limit(self) -> datetime | None:
        if self._allow_future_input or self._future_input_limit_minutes is None:
            return None
        return datetime.now() + timedelta(minutes=self._future_input_limit_minutes)

    def mark_dirty(self):
        """Помечает кеш данных грязным, заставляя обновить границы времени и настройки из БД."""
        self._db_cache_dirty = True
        self._last_settings = None
        self._cached_settings = None
        self._cached_vitals = None
        self._context_worker = None
        self._eff_start = self._eff_end = None
        if self.awaiting_vitals_snapshot:
            self.grid_container.hide()
            self.update_undo_button_state()

    def _cache_saved_vital(self, vital: VitalDTO) -> None:
        cached = list(self._cached_vitals or [])
        vital_id = getattr(vital, "id", None)
        target_minute = self._minute_floor(vital.timestamp)
        replaced = False
        for index, current in enumerate(cached):
            current_id = getattr(current, "id", None)
            current_timestamp = getattr(current, "timestamp", None)
            if (
                vital_id is not None
                and current_id is not None
                and int(current_id) == int(vital_id)
            ) or (
                isinstance(current_timestamp, datetime)
                and self._minute_floor(current_timestamp) == target_minute
            ):
                cached[index] = vital
                replaced = True
                break
        if not replaced:
            cached.append(vital)
        cached.sort(key=lambda item: (getattr(item, "timestamp", datetime.min), int(getattr(item, "id", 0) or 0)))
        self._cached_vitals = cached
        self._has_vitals = bool(cached)
        self._db_cache_dirty = False

    def _cache_deleted_vital(self, vital_id) -> None:
        cached = list(self._cached_vitals or [])
        if vital_id is not None:
            cached = [
                vital
                for vital in cached
                if int(getattr(vital, "id", 0) or 0) != int(vital_id)
            ]
        self._cached_vitals = cached
        self._has_vitals = bool(cached)
        self._db_cache_dirty = False

    def _may_project_vital_confirmation(self, vital_id, revision, snapshot_generation, *, deleting=False) -> bool:
        observed = next(
            (row for row in self._cached_vitals or () if vital_id is not None and getattr(row, "id", None) == vital_id),
            None,
        )
        if observed is not None:
            observed_revision = int(getattr(observed, "revision", 0) or 0)
            confirmed_revision = int(revision or 0)
            return observed_revision < confirmed_revision or (deleting and observed_revision == confirmed_revision)
        # A snapshot received while the write was pending may already show
        # that the row was deleted or replaced. Let the next read confirm it.
        return self._vitals_snapshot_generation == snapshot_generation

    def set_context(self, admission_id, shift_date):
        """Обновляет контекст виджета (пациент/дата) без его пересоздания."""
        context_changed = self._make_time_context_key(admission_id, shift_date) != self._time_context_key
        self.admission_id = admission_id
        self.shift_date = shift_date
        self.time_edit.set_context(self.service, self.shift_date)
        if context_changed:
            self._time_manually_edited = False
        self.mark_dirty()
        if self.awaiting_vitals_snapshot:
            self._request_context()
            return
        
        if self.service:
            try:
                self.s_start, self.s_end = self.service.get_day_period(self.shift_date)
                self.patient = self.service.get_patient(self.admission_id)
                self.refresh_time_only(force=context_changed)
                self.update_undo_button_state()
                self.build_grid()
            except Exception as e:
                from ...app.logger import logger
                logger.error(f"Error updating context in VitalsWidget: {e}")

    def apply_context_snapshot(self, *, patient, settings, effective_bounds, has_vitals: bool, vitals=None):
        self._context_worker = None
        if not settings and self._forced_settings is None:
            self.mark_dirty()
            return
        context_changed = self._time_context_changed()
        if context_changed:
            self._time_manually_edited = False
        self.patient = patient
        self.time_edit.set_context(self.service, self.shift_date)
        self._cached_settings = dict(settings or {})
        self._eff_start, self._eff_end = effective_bounds if effective_bounds else (None, None)
        self._cached_vitals = list(vitals or [])
        self._vitals_snapshot_generation += 1
        self._has_vitals = bool(has_vitals) or bool(self._cached_vitals)
        self._db_cache_dirty = False
        self._last_settings = None
        self.build_grid()
        self.update_undo_button_state()
        self.refresh_time_only(force=context_changed)

    def showEvent(self, event):
        super().showEvent(event)
        self.build_grid()

    def build_grid(self):
        """Перестраивает сетку полей ввода в зависимости от настроек показателей."""
        settings = self._current_settings()
        if settings is None:
            self._request_context()
            return
        self.grid_container.show()
        if self._last_settings == settings:
            return
        self._last_settings = settings.copy()

        self.setUpdatesEnabled(False)
        try:
            focused_widget = QApplication.focusWidget() if self.isVisible() else None

            # Очистка лейаута без удаления основных виджетов
            widgets_to_keep = [
                self.time_edit, self.sys, self.dia, self.pulse, 
                self.temp, self.rr, self.spo2, self.cvp, 
                self.save_btn, self.undo_btn
            ] + list(self._extra_action_widgets)
            
            for i in reversed(range(self.grid_layout.count())):
                item = self.grid_layout.takeAt(0)
                if item.widget():
                    if item.widget() not in widgets_to_keep:
                        item.widget().deleteLater()
                    else:
                        item.widget().hide()
                elif item.layout():
                    while item.layout().count():
                        sub = item.layout().takeAt(0)
                        if sub.widget(): sub.widget().hide()

            row = 0
            
            # Время
            self.grid_layout.addWidget(self.time_edit, row, 0, 1, 2); self.time_edit.show()
            row += 1

            if settings.get('temp'):
                lbl_t = QLabel("Темп:"); self.grid_layout.addWidget(lbl_t, row, 0); lbl_t.show()
                self.grid_layout.addWidget(self.temp, row, 1); self.temp.show()
                row += 1

            if settings.get('ad'):
                lbl_ad = QLabel("АД:"); self.grid_layout.addWidget(lbl_ad, row, 0); lbl_ad.show()
                ad_layout = QHBoxLayout(); ad_layout.setContentsMargins(0,0,0,0)
                ad_layout.addWidget(self.sys); ad_layout.addWidget(self.dia)
                self.grid_layout.addLayout(ad_layout, row, 1)
                self.sys.show(); self.dia.show()
                row += 1

            if settings.get('pulse'):
                lbl_p = QLabel("Пульс:"); self.grid_layout.addWidget(lbl_p, row, 0); lbl_p.show()
                self.grid_layout.addWidget(self.pulse, row, 1); self.pulse.show()
                row += 1

            if settings.get('rr'):
                lbl_rr = QLabel("ЧДД:"); self.grid_layout.addWidget(lbl_rr, row, 0); lbl_rr.show()
                self.grid_layout.addWidget(self.rr, row, 1); self.rr.show()
                row += 1

            if settings.get('spo2'):
                lbl_s = QLabel("SpO2:"); self.grid_layout.addWidget(lbl_s, row, 0); lbl_s.show()
                self.grid_layout.addWidget(self.spo2, row, 1); self.spo2.show()
                row += 1

            if settings.get('cvp'):
                lbl_c = QLabel("ЦВД:"); self.grid_layout.addWidget(lbl_c, row, 0); lbl_c.show()
                self.grid_layout.addWidget(self.cvp, row, 1); self.cvp.show()
                row += 1

            # Кнопки
            self.grid_layout.addWidget(self.save_btn, row, 0, 1, 2); self.save_btn.show()
            self.grid_layout.addWidget(self.undo_btn, row+1, 0, 1, 2); self.undo_btn.show()
            next_action_row = row + 2
            for extra_widget in self._extra_action_widgets:
                self.grid_layout.addWidget(extra_widget, next_action_row, 0, 1, 2)
                extra_widget.show()
                next_action_row += 1

            # 3. Устанавливаем порядок табуляции (Tab order) для всех видимых полей
            tab_chain = [self.time_edit]
            if settings.get('temp'): tab_chain.append(self.temp)
            if settings.get('ad'): tab_chain.extend([self.sys, self.dia])
            if settings.get('pulse'): tab_chain.append(self.pulse)
            if settings.get('rr'): tab_chain.append(self.rr)
            if settings.get('spo2'): tab_chain.append(self.spo2)
            if settings.get('cvp'): tab_chain.append(self.cvp)
            tab_chain.append(self.save_btn)
            tab_chain.append(self.undo_btn)
            tab_chain.extend(self._extra_action_widgets)
            
            for i in range(len(tab_chain) - 1):
                self.setTabOrder(tab_chain[i], tab_chain[i+1])

            if focused_widget and focused_widget.isVisible():
                focused_widget.setFocus()

            # Высота
            visible_fields = sum(1 for k in ['temp', 'ad', 'pulse', 'rr', 'spo2', 'cvp'] if settings.get(k))
            picker_height = max(190, self.time_edit.sizeHint().height())
            calculated_height = 100 + picker_height + (visible_fields * 34) + (len(self._extra_action_widgets) * 38)
            
            # Уведомляем систему о смене размеров
            self.setFixedHeight(calculated_height)
            self.updateGeometry()

            # Ищем и фиксируем высоту всех контейнеров вверх по иерархии
            p = self.parent()
            while p:
                name = p.objectName()
                if name in ["sector_1b", "sector_1b_nurse", "sector_1b_stack"]:
                    p.setFixedHeight(calculated_height)
                    if hasattr(p, 'updateGeometry'): p.updateGeometry()
                p = p.parent()
        finally:
            self.setUpdatesEnabled(True)

    def refresh_time_only(self, *, force: bool = False):
        """Обновляет только предлагаемое время ввода на основе последних данных в БД."""
        if not self.service or not self.admission_id:
            return
        if self.awaiting_vitals_snapshot:
            self._request_context()
            return

        if not force and any(w.hasFocus() for w in [self.time_edit, self.sys, self.dia, self.pulse, self.temp, self.spo2, self.rr, self.cvp]):
            return

        is_editing = any([self.sys.text().strip(), self.dia.text().strip(), self.pulse.text().strip(), 
                         self.temp.text().strip(), self.spo2.text().strip(), self.rr.text().strip(), self.cvp.text().strip()])
        
        if not force and (is_editing or getattr(self, '_time_manually_edited', False)):
            return

        try:
            # Перестраиваем сетку только при смене контекста/настроек.
            # Это заметно снижает лишние layout-пересчеты при периодическом polling.
            if getattr(self, '_db_cache_dirty', True) or self._last_settings is None:
                self.build_grid()
            
            if getattr(self, '_db_cache_dirty', True):
                if self._eff_start is None or self._eff_end is None:
                    self._eff_start, self._eff_end = self.service.get_effective_bounds(self.admission_id, self.shift_date)
                if self._cached_settings is None:
                    if self._cached_vitals is not None:
                        self._has_vitals = bool(self._cached_vitals)
                    else:
                        vitals = self.service.get_vitals(self.admission_id, self.shift_date)
                        self._cached_vitals = list(vitals or [])
                        self._vitals_snapshot_generation += 1
                        self._has_vitals = bool(self._cached_vitals)
                self._db_cache_dirty = False
            
            suggested_time = self.service.suggest_vital_time(
                self.shift_date,
                effective_start=self._eff_start,
                effective_end=self._eff_end,
                has_vitals=self._has_vitals,
            )
            self._set_time_from_service(suggested_time)
            self._time_context_key = self._make_time_context_key(self.admission_id, self.shift_date)
        except Exception as e:
            from ...app.logger import logger
            logger.error(f"Error in refresh_time_only: {e}")

    def update_undo_button_state(self):
        context = self._write_context()
        pending = context in self._pending_contexts or self.awaiting_vitals_snapshot
        self.undo_btn.setEnabled(
            not self._forced_read_only and not pending
            and bool(self.admission_id)
            and (callable(getattr(self.service, "preview_vital_undo", None))
                 or bool(self._undo_by_context.get(context)))
        )
        self.save_btn.setEnabled(not self._forced_read_only and not pending)

    def _write_context(self):
        return (id(self.service), self.admission_id, ShiftService.get_day_period(self.shift_date)[0], getattr(self.service, "_operation_case_id", None))

    def _capture_writer(self):
        capture = getattr(self.service, "capture_vital_writer", None)
        return capture() if callable(capture) else self.service

    def undo_last_vital(self):
        if self._forced_read_only:
            CustomMessageBox.information(self, "Только чтение", "Архивная карта открыта в режиме только чтения.")
            return
        if not self.service: return
        if callable(getattr(self.service, "preview_vital_undo", None)):
            self._undo_confirmed_vital()
            return
        context = self._write_context()
        stack = self._undo_by_context.get(context, [])
        if not stack or context in self._pending_contexts:
            return
        service = self._capture_writer()
        change = dict(stack[-1])
        generation = self._context_generation
        if CustomMessageBox.question(self, "Подтверждение", "Вы уверены, что хотите отменить последнее внесение значений витальных функций?") != CustomMessageBox.Yes:
            return
        opblock_writer = callable(getattr(self.service, "capture_vital_writer", None))
        operation = (lambda: service.undo_vital_change(change)) if opblock_writer else clinical_write(
            service, "undo_vital_change", change,
        )

        def on_success(result, snapshot_generation):
            self._pending_contexts.discard(context)
            stack.pop()
            predecessor = change.get("previous_revision")
            if result.get("revision") is not None and predecessor is not None:
                for previous in reversed(stack):
                    if previous["vital_id"] == change["vital_id"]:
                        if previous["revision"] == predecessor:
                            previous["revision"] = result["revision"]
                        break
            if self._write_context() != context or generation != self._context_generation:
                self.update_undo_button_state()
                return
            revision = result.get("revision", change["revision"])
            deleting = result["action"] == "delete"
            project = self._may_project_vital_confirmation(
                result["vital_id"], revision, snapshot_generation, deleting=deleting,
            )
            if project:
                if deleting:
                    self._cache_deleted_vital(result["vital_id"])
                else:
                    result = dict(result, vital=VitalDTO(**result["vital"]))
                    self._cache_saved_vital(result["vital"])
            self.update_undo_button_state()
            if project:
                self.vital_changed.emit(dict(result, has_vitals=bool(self._has_vitals)))
            elif opblock_writer:
                self.vital_changed.emit({"action": "refresh"})
            self.data_changed.emit()

        def on_error(exc):
            from ...app.logger import logger
            logger.error("Error undoing last vital: %s", exc, exc_info=True)
            self._pending_contexts.discard(context)
            self.update_undo_button_state()
            self._show_write_failure(
                exc, service, context, generation, "Не удалось отменить запись.", operation, submit,
            )

        def submit():
            snapshot_generation = self._vitals_snapshot_generation
            self._submit_vital_write(
                service, f"undo_last_vital:{change['admission_id']}", operation, context,
                lambda result: on_success(result, snapshot_generation), on_error,
            )

        submit()

    def _undo_confirmed_vital(self, *, changed=False):
        from .card_undo_preview import CardUndoPreview, confirm_card_undo
        from rem_card.services.card_entry_undo import UndoSelectionChanged

        service, admission_id = self.service, self.admission_id
        context, generation = self._write_context(), self._context_generation
        if not admission_id or context in self._pending_contexts or self._forced_read_only:
            return

        def is_current():
            return (self._write_context() == context and self._context_generation == generation
                    and not self._forced_read_only)

        def finish():
            self._pending_contexts.discard(context)
            self.update_undo_button_state()

        def refresh():
            refresh_clinical_write_context(service, self.data_changed.emit, admission_id)

        def preview_failed(error):
            finish()
            if is_current():
                show_clinical_write_failure(self, error, message="Не удалось прочитать историю витальных функций.")

        def show_preview(preview):
            if not is_current() or not confirm_card_undo(self, preview, changed=changed) or not is_current():
                finish()
                return
            operation = clinical_write(service, "undo_latest_vital", admission_id, preview["token"])

            def succeeded(_result):
                finish()
                if is_current():
                    refresh()

            def failed(error):
                finish()
                if not is_current():
                    return
                if isinstance(error, UndoSelectionChanged):
                    refresh()
                    if is_current():
                        self._undo_confirmed_vital(changed=True)
                    return
                self._show_write_failure(
                    error, service, context, generation, "Не удалось отменить запись.", operation, submit,
                )

            def submit():
                self._submit_vital_write(service, f"undo_latest_vital:{admission_id}",
                                         operation, context, succeeded, failed)

            submit()

        self._pending_contexts.add(context)
        self.update_undo_button_state()
        CardUndoPreview(self, lambda: service.preview_vital_undo(admission_id), show_preview, preview_failed)

    def save_data(self):
        if self.awaiting_vitals_snapshot:
            return
        context = self._write_context()
        generation = self._context_generation
        if context in self._pending_contexts:
            return
        if self._forced_read_only:
            CustomMessageBox.information(self, "Только чтение", "Архивная карта открыта в режиме только чтения.")
            return
        if not self.service:
            CustomMessageBox.information(self, "Инфо", "В режиме конструктора сохранение отключено")
            return
        
        current_time = self.time_edit.value_str()
        current_dt = self.service.resolve_datetime(current_time, self.shift_date)
        current_minute = self._minute_floor(current_dt)
        
        patient = getattr(self, "patient", None)
        if patient and patient.admission_datetime:
            if current_minute < self._minute_floor(patient.admission_datetime):
                CustomMessageBox.warning(self, "Внимание", f"Пациент поступил в {patient.admission_datetime.strftime('%d.%m %H:%M')}. Ввод данных ранее этого времени невозможен.")
                return

        now_limit = self._future_input_limit()
        if now_limit is not None and current_dt > now_limit:
            CustomMessageBox.warning(
                self,
                "Внимание",
                f"Нельзя вносить показатели более чем на {self._future_input_limit_minutes} минут в будущее.\n"
                f"Лимит: {now_limit.strftime('%H:%M')}",
            )
            return

        try:
            dto = self._vital_dto_from_inputs(current_dt)
            has_real_data = any([dto.sys, dto.dia, dto.pulse, dto.temp, dto.spo2, dto.rr, dto.cvp is not None])
            self._enqueue_vital_save(dto, current_time, has_real_data, context, generation)
        except ValueError as e:
            CustomMessageBox.warning(self, "Ошибка валидации", str(e))

    def _vital_dto_from_inputs(self, current_dt):
        settings = self._current_settings()
        values = {}
        for key, setting, label, lower, upper, is_float, required in (
            ("sys", "ad", "АД Сист.", 0, 300, False, True),
            ("dia", "ad", "АД Диаст.", 0, 300, False, True),
            ("pulse", "pulse", "Пульс", 0, 300, False, True),
            ("temp", "temp", "Температуру", 0.0, 45.0, True, True),
            ("spo2", "spo2", "SpO2", 0, 100, False, True),
            ("rr", "rr", "ЧДД", 0, 100, False, True),
            ("cvp", "cvp", "ЦВД", -1, 50, False, False),
        ):
            value = self._check_vital_range(getattr(self, key), label, lower, upper, is_float) if settings.get(setting) else None
            if settings.get(setting) and required and value is None:
                raise ValueError(f"Необходимо заполнить {label}")
            values[key] = value
        if values["sys"] is not None and values["dia"] is not None and values["dia"] > values["sys"]:
            raise ValueError("АД диаст. не может быть выше систолического")
        return VitalDTO(id=None, admission_id=self.admission_id, timestamp=current_dt, **values)

    @staticmethod
    def _check_vital_range(field, label, min_v, max_v, is_float=False):
        txt = field.text().strip().replace(',', '.')
        if not txt:
            return None
        try:
            value = float(txt) if is_float else int(txt)
        except ValueError:
            raise ValueError(f"Некорректное значение в поле {label}") from None
        if not min_v <= value <= max_v:
            raise ValueError(f"Значение {label} должно быть в диапазоне от {min_v} до {max_v}")
        return value

    def _enqueue_vital_save(self, dto, current_time, has_real_data, context, generation):
        service, shift_date, force = self._capture_writer(), self.shift_date, self._force_vital_status
        allow_inactive = self._allow_inactive_status_input
        opblock_writer = callable(getattr(self.service, "capture_vital_writer", None))
        target_minute = self._minute_floor(dto.timestamp)
        cached_vitals = None if self._cached_vitals is None else tuple(self._cached_vitals)
        loaded_vitals = None
        input_texts = {field: field.text() for field in (self.sys, self.dia, self.pulse, self.temp, self.spo2, self.rr, self.cvp)}

        def on_success(change, snapshot_generation):
            self._pending_contexts.discard(context)
            if isinstance(change, dict) and "vital_id" in change:
                from rem_card.services.vital_undo import VITAL_FIELDS
                dto.id = int(change["vital_id"])
                dto.revision = int(change["revision"])
                for key, value in (change.get("before") or {}).items():
                    if key in VITAL_FIELDS and getattr(dto, key) is None:
                        setattr(dto, key, value)
                if not callable(getattr(service, "preview_vital_undo", None)):
                    stack = self._undo_by_context.setdefault(context, [])
                    stack.append(change)
                    del stack[:-50]
            if self._write_context() != context or generation != self._context_generation:
                self.update_undo_button_state()
                return
            for field in [self.sys, self.dia, self.pulse, self.temp, self.spo2, self.rr, self.cvp]:
                if field.text() == input_texts[field]:
                    field.clear()
            for field in [self.temp, self.sys, self.pulse, self.rr, self.spo2, self.cvp]:
                if field.isVisible() and field.isEnabled() and not field.isReadOnly():
                    field.setFocus()
                    break

            if has_real_data and self.time_edit.value_str() == current_time:
                next_hour = self.service.next_full_hour(current_time, self.shift_date)
                self._set_time_from_service(next_hour)

            project = self._may_project_vital_confirmation(dto.id, dto.revision, snapshot_generation)
            if project:
                if self._cached_vitals is None and loaded_vitals is not None:
                    self._cached_vitals = loaded_vitals
                self._cache_saved_vital(dto)
            self.update_undo_button_state()
            if project:
                self.vital_changed.emit({"action": "upsert", "vital": dto, "has_vitals": True})
            elif opblock_writer:
                self.vital_changed.emit({"action": "refresh"})
            self.data_changed.emit()

        def on_error(exc):
            self._pending_contexts.discard(context)
            self.update_undo_button_state()
            if isinstance(exc, CardVitalStatusError):
                if self._write_context() == context and generation == self._context_generation:
                    CustomMessageBox.warning(self, "Внимание", str(exc))
                    if (
                        exc.next_active_at is not None and self.time_edit.value_str() == current_time
                        and self._write_context() == context and generation == self._context_generation
                    ):
                        limit = self._future_input_limit()
                        next_start = min(exc.next_active_at, limit) if limit is not None else exc.next_active_at
                        self._set_time_from_service(self.service.now_time(next_start, self.shift_date))
                return
            from ...app.logger import logger
            logger.error("Error saving vital values: %s", exc, exc_info=True)
            self._show_write_failure(
                exc, service, context, generation, "Не удалось сохранить витальные функции.", operation, submit,
            )

        def save_operblock():
            nonlocal loaded_vitals
            if cached_vitals is None:
                loaded_vitals = list(service.get_vitals(dto.admission_id, shift_date) or [])
            revision = self._revision_for_minute(cached_vitals or loaded_vitals, target_minute, default=None)
            return service.add_vital(dto, shift_date, force=force, expected_revision=revision)

        if opblock_writer:
            operation = save_operblock
        else:
            revision = self._revision_for_minute(cached_vitals, target_minute, default=EXPECTED_ABSENT)
            vital_id = next((getattr(vital, "id", None) for vital in cached_vitals or ()
                             if self._minute_floor(vital.timestamp) == target_minute), None)
            identity = {"expected_vital_id": int(vital_id)} if vital_id is not None else {}
            if callable(getattr(service, "add_vital_from_card", None)):
                operation = clinical_write(
                    service, "add_vital_from_card", dto, shift_date, force=force,
                    allow_inactive=allow_inactive, expected_revision=revision, **identity,
                )
            else:
                operation = clinical_write(service, "add_vital", dto, shift_date, force=force,
                                           expected_revision=revision, **identity)

        def submit():
            snapshot_generation = self._vitals_snapshot_generation
            self._submit_vital_write(
                service, f"save_vital:{dto.admission_id}", operation, context,
                lambda result: on_success(result, snapshot_generation), on_error,
            )

        submit()

    @staticmethod
    def _revision_for_minute(vitals, target_minute, *, default):
        return next((int(getattr(vital, "revision", 0) or 0) for vital in vitals or ()
                     if VitalsWidget._minute_floor(vital.timestamp) == target_minute), default)

    def _submit_vital_write(self, service, description, operation, context, on_success, on_error):
        self._pending_contexts.add(context)
        self.update_undo_button_state()

        try:
            service.enqueue_write(
                description=description,
                operation=operation,
                on_success=on_success,
                on_error=on_error,
            )
        except Exception as exc:
            on_error(exc)

    def _show_write_failure(self, error, service, context, generation, message, operation, submit):
        def is_current():
            return self._write_context() == context and generation == self._context_generation

        def refresh():
            if is_current():
                refresh_clinical_write_context(service, self.data_changed.emit, context[1])

        def retry():
            if is_current() and context not in self._pending_contexts:
                submit()

        show_clinical_write_failure(
            self, error, message=message, refresh=refresh if is_current() else None,
            retry=retry if is_current() else None, discard=getattr(operation, "discard", None),
        )
