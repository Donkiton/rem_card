import os
from PySide6.QtWidgets import QWidget, QHBoxLayout, QPushButton
from PySide6.QtGui import QIcon
from PySide6.QtCore import QSize, QTimer, Signal
from rem_card.app.logger import logger
from rem_card.ui.shared.async_call import AsyncCallThread, connect_worker_finished
from rem_card.ui.shared.display_settings_storage import (
    DisplaySettingsStorage,
    SECTOR8_BUTTON_SIDE_LEFT,
    SECTOR8_BUTTON_SIDE_RIGHT,
    ordered_visible_ids_by_side,
    role_display_settings_from_payload,
)
from rem_card.ui.styles.theme import STYLE_SECTOR8_BUTTON
from rem_card.ui.styles.theme_runtime import set_widget_style

class Sector8Panel(QWidget):
    """Панель управления в Секторе 8 (Архив, Назад, Настройки, Выход)."""
    settings_clicked = Signal()
    exit_clicked = Signal()
    archive_clicked = Signal()
    refresh_clicked = Signal()
    calculations_clicked = Signal()
    add_patient_clicked = Signal()
    user_report_clicked = Signal()
    user_reports_clicked = Signal()
    roles_clicked = Signal()

    def __init__(self, parent=None, *, preparing=False):
        super().__init__(parent)
        self.icon_dir = os.path.join(os.path.dirname(__file__), "..", "..", "..", "icon")
        self.icon_dir = os.path.normpath(self.icon_dir)
        self._reports_count_worker = None
        self._last_reports_count = 0
        self._is_closing = False
        self._preparing = preparing
        self._roles_available = False
        self.init_ui()

    def init_ui(self):
        self.layout = QHBoxLayout(self)
        self.layout.setContentsMargins(10, 0, 10, 0)
        self.layout.setSpacing(10)

        self.layout.addStretch()

        # 1. Кнопка Архив
        self.btn_archive = QPushButton(" Архив", self)
        archive_icon = os.path.join(self.icon_dir, "binder.png")
        self.btn_archive.setIcon(QIcon(archive_icon))
        self.btn_archive.setIconSize(QSize(18, 18))
        self.btn_archive.setMinimumHeight(32)
        set_widget_style(self.btn_archive, STYLE_SECTOR8_BUTTON)
        self.btn_archive.clicked.connect(self.archive_clicked.emit)

        # 1.1 Кнопка Обновить
        self.btn_refresh = QPushButton(" Обновить", self)
        refresh_icon = os.path.join(self.icon_dir, "refresh.png")
        self.btn_refresh.setIcon(QIcon(refresh_icon))
        self.btn_refresh.setIconSize(QSize(18, 18))
        self.btn_refresh.setMinimumHeight(32)
        set_widget_style(self.btn_refresh, STYLE_SECTOR8_BUTTON)
        self.btn_refresh.clicked.connect(self.refresh_clicked.emit)

        # Кнопка отправки пользовательского репорта
        self.btn_user_report = QPushButton(" Репорт", self)
        report_icon = os.path.join(self.icon_dir, "warning.png")
        self.btn_user_report.setIcon(QIcon(report_icon))
        self.btn_user_report.setIconSize(QSize(18, 18))
        self.btn_user_report.setMinimumHeight(32)
        set_widget_style(self.btn_user_report, STYLE_SECTOR8_BUTTON)
        self.btn_user_report.clicked.connect(self.user_report_clicked.emit)

        # Кнопка просмотра входящих репортов
        self.btn_user_reports = QPushButton(" Репорты", self)
        reports_icon = os.path.join(self.icon_dir, "reports.png")
        self.btn_user_reports.setIcon(QIcon(reports_icon))
        self.btn_user_reports.setIconSize(QSize(18, 18))
        self.btn_user_reports.setMinimumHeight(32)
        set_widget_style(self.btn_user_reports, STYLE_SECTOR8_BUTTON)
        self.btn_user_reports.clicked.connect(self.user_reports_clicked.emit)

        # 1.2 Кнопка Добавить пациента (доступна только в режиме списка коек)
        self.btn_add_patient = QPushButton(" Добавить пациента", self)
        add_icon = os.path.join(self.icon_dir, "add.png")
        self.btn_add_patient.setIcon(QIcon(add_icon))
        self.btn_add_patient.setIconSize(QSize(18, 18))
        self.btn_add_patient.setMinimumHeight(32)
        set_widget_style(self.btn_add_patient, STYLE_SECTOR8_BUTTON)
        self.btn_add_patient.clicked.connect(self.add_patient_clicked.emit)

        # Единая точка входа в клинические калькуляторы
        self.btn_calculations = QPushButton(" Расчёт", self)
        calc_icon = os.path.join(self.icon_dir, "calc.png")
        self.btn_calculations.setIcon(QIcon(calc_icon))
        self.btn_calculations.setIconSize(QSize(18, 18))
        self.btn_calculations.setMinimumHeight(32)
        set_widget_style(self.btn_calculations, STYLE_SECTOR8_BUTTON)
        self.btn_calculations.clicked.connect(self.calculations_clicked.emit)
        self._burn_calc_enabled = False
        self._burn_calc_tooltip = "Калькулятор доступен только из карты пациента"

        # 2. Кнопка Назад
        self.btn_back = QPushButton(" Назад", self)
        back_icon = os.path.join(self.icon_dir, "back.png")
        self.btn_back.setIcon(QIcon(back_icon))
        self.btn_back.setIconSize(QSize(18, 18))
        self.btn_back.setMinimumHeight(32)
        set_widget_style(self.btn_back, STYLE_SECTOR8_BUTTON)

        # Возврат к выбору роли доступен только из единого окна приложения.
        self.btn_roles = QPushButton(" Роли", self)
        roles_icon = os.path.join(self.icon_dir, "role.png")
        self.btn_roles.setIcon(QIcon(roles_icon))
        self.btn_roles.setIconSize(QSize(18, 18))
        self.btn_roles.setMinimumHeight(32)
        set_widget_style(self.btn_roles, STYLE_SECTOR8_BUTTON)
        self.btn_roles.clicked.connect(self.roles_clicked.emit)

        # 3. Кнопка Настройки
        self.btn_settings = QPushButton(" Настройки", self)
        settings_icon = os.path.join(self.icon_dir, "settings.png")
        self.btn_settings.setIcon(QIcon(settings_icon))
        self.btn_settings.setIconSize(QSize(18, 18))
        self.btn_settings.setMinimumHeight(32)
        set_widget_style(self.btn_settings, STYLE_SECTOR8_BUTTON)
        self.btn_settings.clicked.connect(self.settings_clicked.emit)

        # 4. Кнопка Выход
        self.btn_exit = QPushButton(" Выход", self)
        exit_icon = os.path.join(self.icon_dir, "exit.png")
        self.btn_exit.setIcon(QIcon(exit_icon))
        self.btn_exit.setIconSize(QSize(18, 18))
        self.btn_exit.setMinimumHeight(32)
        set_widget_style(self.btn_exit, STYLE_SECTOR8_BUTTON)
        self.btn_exit.clicked.connect(self.exit_clicked.emit)

        from rem_card.ui.shared.emergency_mode_button import create_emergency_mode_button

        self.btn_emergency_mode = create_emergency_mode_button(self)
        set_widget_style(self.btn_emergency_mode, STYLE_SECTOR8_BUTTON)

        self._button_widgets = {
            "archive": self.btn_archive,
            "refresh": self.btn_refresh,
            "emergency_mode": self.btn_emergency_mode,
            "user_report": self.btn_user_report,
            "user_reports": self.btn_user_reports,
            "add_patient": self.btn_add_patient,
            "calculations": self.btn_calculations,
            "settings": self.btn_settings,
            "back": self.btn_back,
            "roles": self.btn_roles,
            "exit": self.btn_exit,
        }
        self._reports_count_timer = QTimer(self)
        self._reports_count_timer.timeout.connect(self.refresh_user_reports_count)
        self.apply_display_settings()
        if not self._preparing:
            self._reports_count_timer.start(60000)
            QTimer.singleShot(0, self.refresh_user_reports_count)

    def _clear_layout(self):
        while self.layout.count():
            self.layout.takeAt(0)

    def apply_display_settings(self):
        try:
            payload = {} if self._preparing else DisplaySettingsStorage().load()
            settings = role_display_settings_from_payload(payload, "doctor")
            section = settings["sector8_buttons"]
            left_order = ordered_visible_ids_by_side(section, SECTOR8_BUTTON_SIDE_LEFT)
            right_order = ordered_visible_ids_by_side(section, SECTOR8_BUTTON_SIDE_RIGHT)
        except Exception:
            order = list(getattr(self, "_button_widgets", {}).keys())
            visible = {button_id: True for button_id in order}
            left_order = [
                button_id
                for button_id in order
                if button_id in {"emergency_mode", "user_report", "user_reports"} and bool(visible.get(button_id, True))
            ]
            right_order = [
                button_id
                for button_id in order
                if button_id not in {"emergency_mode", "user_report", "user_reports"} and bool(visible.get(button_id, True))
            ]

        self._clear_layout()
        for button in self._button_widgets.values():
            button.setVisible(False)
        for button_id in left_order:
            button = self._button_widgets.get(button_id)
            if button is None or (button_id == "roles" and not self._roles_available):
                continue
            button.setVisible(True)
            self.layout.addWidget(button)
        self.layout.addStretch()
        for button_id in right_order:
            button = self._button_widgets.get(button_id)
            if button is None or (button_id == "roles" and not self._roles_available):
                continue
            button.setVisible(True)
            self.layout.addWidget(button)
        from rem_card.ui.shared.emergency_mode_button import sync_emergency_mode_button

        sync_emergency_mode_button(self)
        self.updateGeometry()

    def set_roles_available(self, available: bool):
        available = bool(available)
        if self._roles_available == available:
            return
        self._roles_available = available
        self.apply_display_settings()

    def set_add_patient_enabled(self, enabled: bool):
        button = getattr(self, "btn_add_patient", None)
        if button is None:
            return
        try:
            import shiboken6  # type: ignore

            if not shiboken6.isValid(button):
                return
        except Exception:
            pass
        button.setEnabled(enabled)

    def set_burn_calc_enabled(self, enabled: bool, tooltip: str = ""):
        self._burn_calc_enabled = bool(enabled)
        self._burn_calc_tooltip = str(tooltip or "")

    def burn_calc_state(self) -> tuple[bool, str]:
        return bool(self._burn_calc_enabled), str(self._burn_calc_tooltip or "")

    def refresh_user_reports_count(self):
        button = getattr(self, "btn_user_reports", None)
        if button is None:
            return
        worker = self._reports_count_worker
        if worker is not None and worker.isRunning():
            return
        worker = AsyncCallThread(self._load_user_reports_count, parent=self)
        self._reports_count_worker = worker
        worker.succeeded.connect(self._apply_user_reports_count)
        worker.failed.connect(self._on_user_reports_count_failed)
        connect_worker_finished(worker, self._on_user_reports_count_finished)
        worker.start()

    @staticmethod
    def _load_user_reports_count():
        from rem_card.services.user_reports import UserReportsService

        return int(UserReportsService().count_new_reports() or 0)

    def _apply_user_reports_count(self, count):
        if self._is_closing:
            return
        try:
            count = max(0, int(count or 0))
        except Exception:
            count = 0
        self._last_reports_count = count
        self._set_user_reports_count(count)

    def _on_user_reports_count_failed(self, exc):
        if self._is_closing:
            return
        logger.warning("Doctor reports count refresh failed: %s", exc)
        self._set_user_reports_count(self._last_reports_count)

    def _on_user_reports_count_finished(self, worker):
        if self._reports_count_worker is worker:
            self._reports_count_worker = None

    def _set_user_reports_count(self, count: int):
        button = getattr(self, "btn_user_reports", None)
        if button is None:
            return
        button.setText(f" Репорты ({count})" if count else " Репорты")
        button.setToolTip(f"Новых репортов: {count}" if count else "Новых репортов нет")

    def shutdown(self, timeout_ms: int = 1200):
        self._is_closing = True
        if hasattr(self, "_reports_count_timer") and self._reports_count_timer:
            self._reports_count_timer.stop()
        worker = self._reports_count_worker
        self._reports_count_worker = None
        if worker is not None and worker.isRunning():
            worker.quit()
            worker.wait(timeout_ms)

    def closeEvent(self, event):
        self.shutdown()
        super().closeEvent(event)
