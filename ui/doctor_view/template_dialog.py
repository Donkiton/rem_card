from rem_card.ui.styles.theme_runtime import set_widget_style
from PySide6.QtWidgets import (
    QHBoxLayout, QPushButton, QLabel, QComboBox
)
from PySide6.QtCore import QTimer
from ...services.prescription_engine import engine
from rem_card.ui.shared.base_dialog import BaseStyledDialog

class TemplateSelectionDialog(BaseStyledDialog):
    def __init__(self, parent=None):
        super().__init__("Выбор клинического протокола (шаблона)", parent)
        self.setFixedWidth(450)
        self.selected_template_key = None
        self.catalog_revision = None
        
        self.setup_ui_content()
        
    def setup_ui_content(self):
        from rem_card.ui.styles.theme import BG_CARD, BORDER_RADIUS_SM, BORDER_LIGHT

        set_widget_style(self.content_widget, f"""
            QLabel {{ font-size: 14px; font-weight: bold; color: #2c3e50; background-color: transparent; }}
            QComboBox {{ 
                background-color: {BG_CARD}; 
                border: 1px solid {BORDER_LIGHT};
                border-radius: {BORDER_RADIUS_SM};
                padding: 4px;
                color: #2c3e50;
            }}
        """)
        
        layout = self.content_layout
        layout.setSpacing(15)
        
        layout.addWidget(QLabel("Выберите шаблон для загрузки:"))

        self._catalog_status = QLabel()
        self._catalog_status.setVisible(False)
        layout.addWidget(self._catalog_status)
        
        self.template_combo = QComboBox()
        layout.addWidget(self.template_combo)
        layout.addStretch()
        
        # --- Кнопки ---
        btn_layout = QHBoxLayout()
        btn_cancel = QPushButton("Отмена")
        btn_cancel.setObjectName("DialogOkBtn")
        btn_cancel.clicked.connect(self.reject)
        
        self.btn_apply = QPushButton("Загрузить шаблон")
        self.btn_apply.setObjectName("DialogOkBtn")
        self.btn_apply.clicked.connect(self.apply_selection)
        
        btn_layout.addWidget(btn_cancel)
        btn_layout.addStretch()
        btn_layout.addWidget(self.btn_apply)
        layout.addLayout(btn_layout)

        self._catalog_poll_timer = QTimer(self)
        self._catalog_poll_timer.setInterval(100)
        self._catalog_poll_timer.timeout.connect(self._refresh_templates)
        self._refresh_templates(sync_legacy=True)

    def _refresh_templates(self, *, sync_legacy=False):
        if not engine.ensure_catalog_ready(sync_legacy=sync_legacy, force_check=sync_legacy):
            status = str(getattr(engine, "catalog_status", "pending") or "pending").lower()
            self.template_combo.clear()
            self.template_combo.addItem(
                "Справочники временно недоступны"
                if status == "unverified" else "Загрузка справочников…"
            )
            self.template_combo.setEnabled(False)
            self.btn_apply.setEnabled(False)
            self._catalog_status.setText(
                "Повторяем проверку соединения с БД настроек."
                if status == "unverified" else "Ожидание локального кэша справочников…"
            )
            self._catalog_status.setVisible(True)
            if bool(getattr(engine, "catalog_loading", False)) and not self._catalog_poll_timer.isActive():
                self._catalog_poll_timer.start()
            return

        self._catalog_poll_timer.stop()
        status = str(getattr(engine, "catalog_status", "ready") or "ready").lower()
        if status == "stale":
            self._catalog_status.setText(
                "Используются последние сохранённые справочники (проверка БД не удалась)."
            )
            self._catalog_status.setVisible(True)
        else:
            self._catalog_status.setVisible(False)
        previous = self.template_combo.currentData()
        self.template_combo.clear()
        self.catalog_revision = engine.displayed_catalog_revision()
        for key, data in engine.templates.items():
            self.template_combo.addItem(data.get("name", key), key)
        index = self.template_combo.findData(previous) if previous is not None else -1
        if index >= 0:
            self.template_combo.setCurrentIndex(index)
        self.template_combo.setEnabled(bool(self.template_combo.count()))
        self.btn_apply.setEnabled(bool(self.template_combo.count()))
        if not self.template_combo.count():
            self.template_combo.addItem("— Нет доступных шаблонов —")
            self.template_combo.setEnabled(False)
        
    def apply_selection(self):
        if self.catalog_revision != engine.managed_catalog_revision():
            self._refresh_templates()
            self._catalog_status.setText("Шаблоны обновились. Проверьте выбор.")
            self._catalog_status.setVisible(True)
            return
        t_key = self.template_combo.currentData()
        if t_key:
            self.selected_template_key = t_key
            self.accept()

    def closeEvent(self, event):
        self._catalog_poll_timer.stop()
        super().closeEvent(event)
