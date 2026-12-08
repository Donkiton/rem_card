from rem_card.ui.styles.theme_runtime import set_widget_style
from rem_card.ui.shared.custom_message_box import CustomMessageBox
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QLineEdit, QListWidget, QLabel
)
from PySide6.QtCore import Qt, Signal, QTimer
from rem_card.ui.styles.context_menu_style import (
    build_line_edit_context_menu,
    install_russian_line_edit_context_menu,
)
from ...services.prescription_engine import engine


class PrescriptionInputWidget(QWidget):
    prescription_generated = Signal(str) # Сигнал, испускаемый при готовом назначении
    
    def __init__(self, parent=None):
        super().__init__(parent)
        self.matches = []
        self._settings_checked_for_current_query = False
        self._keep_input_after_emit = False
        self._suggestions_revision = None
        self.active_submission_revision = None
        self.setup_ui()
        
    def focusOutEvent(self, event):
        self.list_widget.hide()
        super().focusOutEvent(event)
        
    def hide_list(self):
        if not self.list_widget.isHidden():
            self.list_widget.hide()

    def _catalog_ready(self, *, sync_legacy=False, force_check=False) -> bool:
        return engine.ensure_catalog_ready(sync_legacy=sync_legacy, force_check=force_check)

    def _catalog_is_loading(self) -> bool:
        return bool(getattr(engine, "catalog_loading", False))

    def _catalog_status_text(self) -> str:
        status = str(getattr(engine, "catalog_status", "pending") or "pending").lower()
        if status == "stale":
            return "Используются последние сохранённые справочники (проверка БД не удалась)."
        if status == "unverified":
            return "Справочники временно недоступны; повторяем проверку."
        return "Загрузка справочников…"

    def _refresh_catalog_state(self, *, sync_legacy=False, force_check=False) -> bool:
        ready = self._catalog_ready(sync_legacy=sync_legacy, force_check=force_check)
        if ready:
            if str(getattr(engine, "catalog_status", "ready") or "ready").lower() == "stale":
                self._catalog_status.setText(self._catalog_status_text())
                self._catalog_status.show()
            else:
                self._catalog_status.hide()
            self._catalog_poll_timer.stop()
            return True
        if self._catalog_is_loading():
            self._catalog_status.setText(self._catalog_status_text())
            self._catalog_status.show()
            if not self._catalog_poll_timer.isActive():
                self._catalog_poll_timer.start()
        else:
            self._catalog_status.hide()
        return False

    def _poll_catalog(self):
        if self._refresh_catalog_state() and self.input_field.text().strip():
            self.on_text_changed(self.input_field.text())
        
    def setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        
        # Строка поиска/ввода
        self.input_field = QLineEdit()
        self.input_field.setPlaceholderText("Введите препарат...")
        set_widget_style(self.input_field, """
            QLineEdit {
                font-size: 14px; 
                padding: 5px;
                border: 1px solid #ced4da;
                border-radius: 4px;
            }
            QLineEdit:focus {
                border: 2px solid #bdc4c8; 
                outline: none;
            }
        """)
        layout.addWidget(self.input_field)

        self._catalog_status = QLabel("Загрузка справочников…")
        self._catalog_status.setVisible(False)
        set_widget_style(self._catalog_status, "color: #6c757d; font-size: 11px; padding: 1px 5px;")
        layout.addWidget(self._catalog_status)

        self._catalog_poll_timer = QTimer(self)
        self._catalog_poll_timer.setInterval(100)
        self._catalog_poll_timer.timeout.connect(self._poll_catalog)
        
        # Используем QListWidget как дочернее окно, позиционируемое абсолютно
        self.list_widget = QListWidget(self)
        self.list_widget.setWindowFlags(Qt.ToolTip | Qt.FramelessWindowHint)
        self.list_widget.setFocusPolicy(Qt.NoFocus)
        set_widget_style(self.list_widget, "border: 1px solid gray; background-color: white; font-size: 14px;")
        self.list_widget.hide()
        
        # Подключения
        self.input_field.textChanged.connect(self.on_text_changed)
        self.input_field.returnPressed.connect(self.on_enter)
        install_russian_line_edit_context_menu(self.input_field)
        self.list_widget.itemClicked.connect(self.on_item_clicked)
        
        # Переопределяем event filter для QLineEdit чтобы скрывать список при потере фокуса
        self.input_field.installEventFilter(self)

    def _build_input_context_menu(self):
        return build_line_edit_context_menu(self.input_field)

    def eventFilter(self, obj, event):
        from PySide6.QtCore import QEvent
        if obj is self.input_field and event.type() == QEvent.FocusOut:
            # Даем небольшую задержку, чтобы клик по QListWidget успел обработаться
            from PySide6.QtCore import QTimer
            QTimer.singleShot(100, self.hide_list)
        return super().eventFilter(obj, event)
        
    def on_text_changed(self, text):
        if not text:
            self._settings_checked_for_current_query = False
            self.list_widget.hide()
            self._refresh_catalog_state()
            return

        if not self._refresh_catalog_state(sync_legacy=True, force_check=not self._settings_checked_for_current_query):
            self._settings_checked_for_current_query = False
            self.matches = []
            self.list_widget.clear()
            self.list_widget.hide()
            return

        self._settings_checked_for_current_query = True
        self._suggestions_revision = engine.displayed_catalog_revision()
            
        self.list_widget.clear()
        self.matches = []
        
        text_lower = text.lower().strip()
        
        # Проверяем * (star_alias)
        if "*" in text_lower:
            # Звезда обрабатывается только по Enter, скрываем автокомплит
            self.list_widget.hide()
            return
            
        # Ищем совпадения по алиасам и латыни
        for key, data in engine.drugs.items():
            latin = data.get("latin", "").lower()
            aliases = [a.lower() for a in data.get("aliases", [])]
            
            if text_lower in latin or any(text_lower in a for a in aliases):
                self.matches.append((key, data))
                # Выводим красивое название
                display_name = data.get("latin", key)
                admin_type = data.get("admin_type", "")
                
                type_map = {
                    "bolus": " (болюс)",
                    "infusion": " (инфузия)",
                    "continuous": " (доз.)",
                    "per_os": " (per os)",
                    "per_rectum": " (per rectum)"
                }
                type_str = type_map.get(admin_type, "")
                
                self.list_widget.addItem(f"{display_name}{type_str}")
                
        if self.matches:
            # Позиционируем прямо под полем ввода (в глобальных координатах)
            pos = self.input_field.mapToGlobal(self.input_field.rect().bottomLeft())
            self.list_widget.setGeometry(pos.x(), pos.y(), self.input_field.width(), 150)
            self.list_widget.show()
        else:
            self.list_widget.hide()
            
    def on_item_clicked(self):
        if self._suggestions_revision != engine.managed_catalog_revision():
            self.on_text_changed(self.input_field.text())
            return
        idx = self.list_widget.currentRow()
        if 0 <= idx < len(self.matches):
            key, _ = self.matches[idx]
            # Важно: передаем ключ препарата отдельно, чтобы не полагаться на текст в поле
            self.process_prescription(key, self.input_field.text())
            
    def on_enter(self):
        text = self.input_field.text().strip()
        if not text:
            return

        if not self._refresh_catalog_state(sync_legacy=True, force_check=True):
            if text.casefold() in {"ruki", "ruchnoivvod"}:
                self.process_prescription(text, text)
            return
        if self._suggestions_revision != engine.managed_catalog_revision():
            self.on_text_changed(text)
            return
            
        # 1. Проверяем звездочку
        if "*" in text:
            drug_key, drug_data = engine.detect_star_drug(text)
            if drug_key:
                self.process_prescription(drug_key, text, use_default=True)
                return
                
        # 2. Если выбран элемент из списка
        if not self.list_widget.isHidden() and self.list_widget.currentRow() >= 0:
            self.on_item_clicked()
            return
            
        # 3. Если просто ввели текст, берем первое совпадение
        if self.matches:
            key, _ = self.matches[0]
            self.process_prescription(key, text)
            
    def process_prescription(self, drug_key, raw_text, use_default=False):
        from .administration_dialog import ManualEntryDialog, DrugCharacteristicsDialog
        # Специальная обработка ручного ввода
        if drug_key.lower() in ("ruchnoivvod", "ruki"):
            dlg = ManualEntryDialog(self)
            if dlg.exec():
                self.finish_prescription(dlg.result_text)
            return

        if not self._refresh_catalog_state():
            return

        revision = engine.displayed_catalog_revision()
        # 1. Парсим дозу из введенного текста (на случай, если она там есть)
        dose = engine.parse_dose(raw_text)
        drug_data = engine.drugs.get(drug_key, {})
        
        if not drug_data:
             CustomMessageBox.warning(self, "Ошибка", "Препарат не найден в базе!")
             return

        # 2. Если это быстрый ввод (звездочка), используем дефолты сразу
        if use_default:
            presc_text = f"{drug_key} {dose if dose is not None else drug_data.get('default_dose', 0)}"
            res = engine.build_prescription(presc_text, dilution_choice=drug_data.get("default_dilution"))
            if res.get("loading"):
                self._refresh_catalog_state()
                return
            if "result" in res:
                self.finish_prescription(res["result"], revision=revision)
            return

        # 3. Для обычного выбора открываем окно "Выберите характеристики препарата"
        from .administration_dialog import MultiCompCharacteristicsDialog
        
        if drug_data.get("is_multicomp"):
            dlg = MultiCompCharacteristicsDialog(drug_key, parent=self)
        else:
            dlg = DrugCharacteristicsDialog(drug_key, initial_dose=dose, parent=self)
            
        if dlg.exec():
            # Новый диалог возвращает уже готовую строку в result_text (как ManualEntryDialog)
            self.finish_prescription(dlg.result_text, revision=revision)
            
    def finish_prescription(self, result_text, *, revision=None):
        if revision is not None and revision != engine.managed_catalog_revision():
            CustomMessageBox.warning(self, "Назначения", "Справочник изменился. Выберите препарат повторно.")
            self.on_text_changed(self.input_field.text())
            return
        self.active_submission_revision = revision
        self._settings_checked_for_current_query = False
        self.list_widget.hide()
        try:
            self.prescription_generated.emit(result_text)
        finally:
            self.active_submission_revision = None
        if self._keep_input_after_emit:
            self._keep_input_after_emit = False
            return
        self.input_field.clear()

    def restore_input(self, text: str) -> None:
        """Restore an emitted draft when its consumer is temporarily waiting."""
        self._keep_input_after_emit = True
        self.input_field.setText(str(text or ""))

    def closeEvent(self, event):
        self._catalog_poll_timer.stop()
        super().closeEvent(event)
