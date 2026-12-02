from PySide6.QtWidgets import (QWidget, QVBoxLayout, QStackedWidget, QSizePolicy)
from PySide6.QtCore import Qt, QTimer, Signal
from rem_card.app.foreground_activity import mark_foreground_activity
from rem_card.app.logger import logger
from rem_card.app.local_metrics import record_metric
from rem_card.ui.shared.loading_overlay import hide_app_loading, show_app_loading
from rem_card.ui.shared.display_settings_storage import (
    DisplaySettingsStorage,
    w1a_upcoming_orders_enabled,
    w1b_lower_sector_enabled,
)
from .layout_components import CurrentPageStack, SectorFactory, SplitterManager
from .w1_handoff import W1LayoutHandoff
import time


# Нижний ряд 5/6/7a оставлен в дереве виджетов для быстрого восстановления.
# Чтобы вернуть его на вкладку, добавьте название вкладки в этот набор.
# Сектора 5–7 больше не используются как контейнер питания; отдельная вкладка
# занимает центральную область, поэтому пустой нижний ряд всегда скрыт.
BOTTOM_ROW_VISIBLE_TABS = frozenset()
TAB_FOREGROUND_ACTIVITY_TTL_SEC = 5.0


def _tab_foreground_activity_name(tab_name: str) -> str:
    normalized = str(tab_name or "").strip().lower()
    mapping = {
        "витальные функции": "tab_vitals",
        "назначения": "tab_orders",
        "баланс жидкости": "tab_balance",
        "диета": "tab_diet",
        "пероральное питание": "tab_diet",
        "движение": "tab_movement",
        "события": "tab_movement",
        "ивл": "tab_ventilation",
        "процедуры": "tab_procedures",
        "анализы": "tab_labs",
        "печать": "tab_print",
    }
    return mapping.get(normalized, "tab_open")


class RemCardLayoutManager(QWidget):
    selection_mode_changed = Signal(str)

    def __init__(
        self,
        role="Врач",
        patient_service=None,
        remcard_service=None,
        parent=None,
        operblock_service=None,
        w1_handoff: W1LayoutHandoff | None = None,
        prepared_sectors: dict | None = None,
    ):
        super().__init__(parent)
        if w1_handoff is not None and w1_handoff.role != "doctor":
            raise ValueError("Doctor layout received a non-doctor W1 handoff")
        self.role = role
        self.patient_service = patient_service
        self.remcard_service = remcard_service
        self.operblock_service = operblock_service
        self._w1_handoff = w1_handoff
        if prepared_sectors is not None and w1_handoff is None:
            raise ValueError("Prepared sectors require an existing W1 handoff")
        self._prepared_sectors = prepared_sectors
        self.current_admission_id = None
        self.current_date = None
        self.current_mode = "normal"
        self._archive_last_change_id = (
            int(w1_handoff.archive_last_change_id)
            if w1_handoff is not None
            else -1
        )
        self._first_card_mode_switch_done = False
        self._events_status_handlers = []
        self._events_patient_context = None
        self._events_shift_context = None
        self._current_status_dto = None
        self._current_status_admission_id = None
        self._plan_card_mode = False
        
        # Единый таймер для стабилизации размеров (предотвращает вылеты)
        self._fix_timer = QTimer(self)
        self._fix_timer.setSingleShot(True)
        self._fix_timer.timeout.connect(self._post_restore_fix)
        
        self.init_ui()

    def _align_doctor_7b_chrome(self):
        margins = self.sector_7na_b.main_layout_v.contentsMargins()
        for sector in (
            self.sector_7vit_b,
            self.sector_7bal_b,
            self.sector_7events_b,
            self.sector_7diet_b,
            self.sector_7ivl_b,
            self.sector_7proc_b,
            self.sector_7anal_b,
            self.sector_7print_b,
        ):
            sector.main_layout_v.setContentsMargins(
                margins.left(),
                margins.top(),
                margins.right(),
                margins.bottom(),
            )

    def init_ui(self):
        self.main_layout = QVBoxLayout(self)
        self.main_layout.setContentsMargins(0, 0, 0, 0)
        self.main_layout.setSpacing(0)

        # 1. Создание секторов
        sectors = self._prepared_sectors if self._prepared_sectors is not None else SectorFactory.create_all_sectors(
            include_optional_tabs=False,
            role_hint="doctor",
            include_balance_sections=False,
            include_w1_sectors=self._w1_handoff is None,
        )
        self._prepared_sectors = None
            
        for name, instance in sectors.items():
            setattr(self, name, instance)
        if self._w1_handoff is not None:
            self.sector_w1b = self._w1_handoff.sector_w1b

        from ..rem_card_sectors.sector_7tab_b import (
            Sector7anal_b,
            Sector7diet_b,
            Sector7events_b,
            Sector7ivl_b,
            Sector7print_b,
            Sector7proc_b,
        )

        self.sector_7events_b = Sector7events_b()
        self.sector_7diet_b = Sector7diet_b()
        self.sector_7ivl_b = Sector7ivl_b()
        self.sector_7proc_b = Sector7proc_b()
        self.sector_7anal_b = Sector7anal_b()
        self.sector_7print_b = Sector7print_b()
        self._align_doctor_7b_chrome()

        # 2. Сборка структурных компонентов
        # Правая колонка баланса (3a, 3b, 4a)
        self.sector_3_4_container = SplitterManager.create_splitter(Qt.Vertical)
        self.sector_3_4_container.addWidget(self.sector_3a)
        self.sector_3_4_container.addWidget(self.sector_3b)
        self.sector_3_4_container.addWidget(self.sector_4a)
        self.sector_3_4_container.setChildrenCollapsible(False)
        self.sector_3_4_container.setFixedHeight(186 + 204 + 65)

        self.sector_3_4_spacer = QWidget()
        self.sector_3_4_wrapper = QWidget()
        # Фиксируем ширину 240 пикселей для всех вкладок
        self.sector_3_4_wrapper.setFixedWidth(240)
        wrapper_layout = QVBoxLayout(self.sector_3_4_wrapper)
        # Правый край рамок правой колонки совпадает с верхними секторами.
        wrapper_layout.setContentsMargins(1, 2, 0, 4)
        wrapper_layout.setSpacing(0)
        wrapper_layout.addWidget(self.sector_3_4_container)
        wrapper_layout.addWidget(self.sector_3_4_spacer)

        # Центр: Стек для разных вкладок
        self.vitals_stack = QStackedWidget()
        self.vitals_stack.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Expanding)
        
        # Вкладка Витальные функции
        self.vitals_splitter = SplitterManager.create_splitter(Qt.Horizontal)
        self.vitals_splitter.addWidget(self.sector_2g)
        self.vitals_splitter.addWidget(self.sector_2v)
        self.vitals_stack.addWidget(self.vitals_splitter)
        
        # Вкладка Баланс (Новая структура)
        self.balance_tab_widget = QWidget()
        self.balance_tab_layout = QVBoxLayout(self.balance_tab_widget)
        self.balance_tab_layout.setContentsMargins(0, 0, 0, 0)
        self.balance_tab_layout.setSpacing(2)
        self.balance_top_splitter = None
        self._balance_grid_wrapper = None
        self._balance_tab_initialized = False

        # Вкладка Назначения создаётся лениво: на W1 она не нужна, а импорт
        # doctor orders тянет заметную часть startup.
        self._orders_tab_placeholder = QWidget()
        self.vitals_stack.addWidget(self._orders_tab_placeholder)

        self.vitals_stack.addWidget(self.balance_tab_widget)

        # Вкладка События (ленивая инициализация содержимого)
        self.events_tab_widget = QWidget()
        self._events_layout = QVBoxLayout(self.events_tab_widget)
        self._events_layout.setContentsMargins(0, 0, 0, 0)
        self.sector_events = None
        self.vitals_stack.addWidget(self.events_tab_widget)

        # Вкладка ИВЛ (ленивая инициализация содержимого)
        self.ivl_tab_widget = QWidget()
        self._ivl_layout = QVBoxLayout(self.ivl_tab_widget)
        self._ivl_layout.setContentsMargins(0, 0, 0, 0)
        self._ivl_initialized = False
        self.vitals_stack.addWidget(self.ivl_tab_widget)

        # Вкладка Процедуры (ленивая инициализация содержимого)
        self.proc_tab_widget = QWidget()
        self._proc_layout = QVBoxLayout(self.proc_tab_widget)
        self._proc_layout.setContentsMargins(0, 0, 0, 0)
        self._proc_initialized = False
        self.vitals_stack.addWidget(self.proc_tab_widget)

        # Вкладка Анализы (ленивая инициализация содержимого)
        self.anal_tab_widget = QWidget()
        self._anal_layout = QVBoxLayout(self.anal_tab_widget)
        self._anal_layout.setContentsMargins(0, 0, 0, 0)
        self._anal_initialized = False
        self.vitals_stack.addWidget(self.anal_tab_widget)

        # Вкладка Печать (ленивая инициализация содержимого)
        self.print_tab_widget = QWidget()
        self._print_layout = QVBoxLayout(self.print_tab_widget)
        self._print_layout.setContentsMargins(0, 0, 0, 0)
        self._print_initialized = False
        self.vitals_stack.addWidget(self.print_tab_widget)

        # Полноразмерная вкладка перорального питания. Содержимое подключается
        # владельцем карты после привязки RemCardService и роли.
        self.oral_nutrition_tab_widget = QWidget()
        self._oral_nutrition_layout = QVBoxLayout(self.oral_nutrition_tab_widget)
        self._oral_nutrition_layout.setContentsMargins(0, 0, 0, 0)
        self.vitals_stack.addWidget(self.oral_nutrition_tab_widget)

        # Основной ряд (Центр + Правая колонка)
        self.mid_row = SplitterManager.create_splitter(Qt.Horizontal)
        self.left_content_splitter = SplitterManager.create_splitter(Qt.Vertical)
        self.left_content_splitter.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Expanding)
        self.left_content_splitter.setChildrenCollapsible(False)

        self._doctor_7b_min_height = 160
        target_h = self._doctor_7b_min_height

        self.sector_7b_mode_stack = QStackedWidget()
        self.sector_7b_mode_stack.addWidget(self.sector_7na_b)
        self.mid_row.setChildrenCollapsible(False)

        # Нижний ряд
        self.sector_5.setFixedHeight(target_h)
        self.sector_6.setFixedHeight(target_h)
        self.sector_7vit_a.setFixedHeight(target_h)
        self.sector_7vit_b.setFixedHeight(target_h)
        self.sector_7bal_a.setFixedHeight(target_h)
        self.sector_7bal_b.setFixedHeight(target_h)
        self.sector_7na_b.setFixedHeight(target_h)
        self.sector_7events_b.setFixedHeight(target_h)
        self.sector_7diet_b.setFixedHeight(target_h)
        self.sector_7ivl_b.setFixedHeight(target_h)
        self.sector_7proc_b.setFixedHeight(target_h)
        self.sector_7anal_b.setFixedHeight(target_h)
        self.sector_7print_b.setFixedHeight(target_h)
        
        self.sector_7a_stack = QStackedWidget()
        self.sector_7a_stack.addWidget(self.sector_7vit_a)
        self.sector_7a_stack.addWidget(self.sector_7bal_a)
        
        self.sector_7b_stack = QStackedWidget()
        self.sector_7b_stack.addWidget(self.sector_7vit_b)
        self.sector_7b_stack.addWidget(self.sector_7bal_b)
        self.sector_7b_stack.addWidget(self.sector_7events_b)
        self.sector_7b_stack.addWidget(self.sector_7ivl_b)
        self.sector_7b_stack.addWidget(self.sector_7proc_b)
        self.sector_7b_stack.addWidget(self.sector_7anal_b)
        self.sector_7b_stack.addWidget(self.sector_7print_b)
        self.sector_7b_stack.addWidget(self.sector_7diet_b)
        self.sector_7b_mode_stack.addWidget(self.sector_7b_stack)
        self.sector_7b_mode_stack.setCurrentIndex(1)
        wrapper_layout.addWidget(self.sector_7b_mode_stack)
        
        self.bottom_row = SplitterManager.create_splitter(Qt.Horizontal)
        self.bottom_row.setFixedHeight(target_h)
        self.bottom_row.addWidget(self.sector_5)
        self.bottom_row.addWidget(self.sector_6)
        self.bottom_row.addWidget(self.sector_7a_stack)
        self.bottom_row.setStretchFactor(0, 1)
        self.bottom_row.setStretchFactor(1, 1)
        self.bottom_row.setStretchFactor(2, 1)
        self._apply_bottom_row_visibility("Витальные функции")

        # Вертикальная сборка контента
        self.left_content_splitter.addWidget(self.vitals_stack)
        self.left_content_splitter.addWidget(self.bottom_row)
        self.mid_row.addWidget(self.left_content_splitter)
        self.mid_row.addWidget(self.sector_3_4_wrapper)
        self.mid_row.setStretchFactor(0, 1)
        self.mid_row.setStretchFactor(1, 0)

        self.content_splitter = self.mid_row

        # Левая колонка и правая область.
        # Собираем 4б+4в так же, как W1-строку: без скрытого splitter-pass и зазоров.
        self.sector_4b.main_layout_v.setContentsMargins(0, 0, 0, 0)
        self.sector_4b.content_layout.setContentsMargins(0, 0, 0, 0)
        self.sector_4v.main_layout_v.setContentsMargins(0, 0, 0, 0)
        self.sector_4v.content_layout.setContentsMargins(7, 3, 10, 3)
        self.sector_4_container = QWidget()
        sector_4_layout = QVBoxLayout(self.sector_4_container)
        sector_4_layout.setContentsMargins(0, 0, 0, 0)
        sector_4_layout.setSpacing(0)
        sector_4_layout.addWidget(self.sector_4b)
        sector_4_layout.addWidget(self.sector_4v)
        self.sector_4_container.setFixedHeight(98)
        self.sector_4_container.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        
        self.tab_splitter = SplitterManager.create_splitter(Qt.Vertical)
        # self.sector_2b выносим в общий контейнер с 2a
        self.tab_splitter.addWidget(self.content_splitter)

        # Объединяем сектор 2a и 2b в один контейнер без разделителя
        self.sector_2_wrapper = QWidget()
        s2_layout = QVBoxLayout(self.sector_2_wrapper)
        s2_layout.setContentsMargins(0, 0, 0, 0)
        s2_layout.setSpacing(0)
        s2_layout.addWidget(self.sector_2a)
        s2_layout.addWidget(self.sector_2b)

        # Оригинальная правая область (Карта: W + E)
        self.right_area = QWidget()
        right_layout = QVBoxLayout(self.right_area)
        # W1 первая строка имеет верхний отступ 5px от сектора 8; карта должна
        # начинаться с тем же визуальным зазором.
        right_layout.setContentsMargins(0, 5, 0, 0)
        right_layout.setSpacing(0)
        
        # Используем обычный QVBoxLayout вместо сплиттера для устранения микро-зазоров между шапкой и контентом
        right_layout.addWidget(self.sector_4_container)
        right_layout.addSpacing(5)
        right_layout.addWidget(self.sector_2_wrapper)
        right_layout.addWidget(self.tab_splitter)
        
        # --- Режим выбора пациента (W1) ---
        self.selection_stack = QStackedWidget()
        self.selection_stack.setObjectName("selection_stack")
        
        # 0. Слой карты (W + E)
        self.selection_stack.addWidget(self.right_area)
        
        # 1. Слой списка коек (W1)
        if self._w1_handoff is not None:
            self.beds_view = self._w1_handoff.beds_view
            self.beds_selection_widget = self._w1_handoff.beds_selection_widget
        else:
            self.beds_view = QWidget()
            beds_layout = QVBoxLayout(self.beds_view)
            beds_layout.setContentsMargins(0, 0, 0, 0)
            from ...app.logger import logger
            logger.debug(f"RemCardLayoutManager init_ui: patient_service={self.patient_service}")
            if self.patient_service:
                # Передаем оба сервиса в BedsSelectionWidget
                # remcard_service может прийти как аргумент init или быть установлен позже
                from ..doctor_view.components.beds_selection_widget import BedsSelectionWidget
                self.beds_selection_widget = BedsSelectionWidget(
                    self.patient_service,
                    self.remcard_service,
                    auto_initial_refresh=False,
                )
                beds_layout.addWidget(self.beds_selection_widget)
            else:
                logger.warning("RemCardLayoutManager init_ui: NO patient_service PROVIDED!")
        self.selection_stack.addWidget(self.beds_view)
            
        # 2. Слой общего архива
        if self._w1_handoff is not None:
            self.archive_view = self._w1_handoff.archive_view
            self._archive_layout = self.archive_view.layout()
            self.archive_widget = self._w1_handoff.archive_widget
        else:
            self.archive_view = QWidget()
            self._archive_layout = QVBoxLayout(self.archive_view)
            self._archive_layout.setContentsMargins(0, 0, 0, 0)
            self.archive_widget = None
        self.selection_stack.addWidget(self.archive_view)
            
        # 3. Слой админ-панели
        if self._w1_handoff is not None:
            self.admin_view = self._w1_handoff.admin_view
            self._admin_layout = self.admin_view.layout()
            self.admin_widget = self._w1_handoff.admin_widget
        else:
            self.admin_view = QWidget()
            self._admin_layout = QVBoxLayout(self.admin_view)
            self._admin_layout.setContentsMargins(0, 0, 0, 0)
            self.admin_widget = None
        self.selection_stack.addWidget(self.admin_view)

        # 4. Слой встроенного журнала
        if self._w1_handoff is not None:
            self.journal_view = self._w1_handoff.journal_view
            self._journal_layout = self.journal_view.layout()
            self.journal_widget = self._w1_handoff.journal_widget
        else:
            self.journal_view = QWidget()
            self._journal_layout = QVBoxLayout(self.journal_view)
            self._journal_layout.setContentsMargins(0, 0, 0, 0)
            self.journal_widget = None
        self.selection_stack.addWidget(self.journal_view)

        self.lower_area = SplitterManager.create_splitter(Qt.Horizontal)
        self.left_column = QWidget()
        self.left_column.setFixedWidth(250)
        self.l_layout = QVBoxLayout(self.left_column)
        self.l_layout.setContentsMargins(0, 0, 0, 0)
        self.l_layout.setSpacing(0)
        
        # Контейнер для 1а / W1а (как у медсестры)
        self.sector_1a_stack = CurrentPageStack()
        if self._w1_handoff is not None:
            self.sector_w1a = self._w1_handoff.sector_w1a
            self.sector_w1c = self._w1_handoff.sector_w1c
        else:
            from ..rem_card_sectors.sector_w1a import SectorW1a
            self.sector_w1a = SectorW1a(self.remcard_service, role="doctor", auto_initial_refresh=False)
            self.sector_w1c = None
        
        self.sector_1a_stack.addWidget(self.sector_1a)  # index 0: 1а (карта)
        self.sector_1a_stack.addWidget(self.sector_w1a) # index 1: W1а (койки)
        if self.sector_w1c is not None:
            self.sector_1a_stack.addWidget(self.sector_w1c)
        
        self.l_layout.addWidget(self.sector_1a_stack, 1)
        
        # Контейнер для 1б / W1b
        self.sector_1b_stack = CurrentPageStack()
        self.sector_1b_stack.addWidget(self.sector_1b)  # index 0: 1б (карта)
        self.sector_1b_stack.addWidget(self.sector_w1b) # index 1: W1b (койки)
        
        self.l_layout.addWidget(self.sector_1b_stack, 0)
        
        self.lower_area.addWidget(self.left_column)
        self.lower_area.addWidget(self.selection_stack)

        self.v_splitter_top = SplitterManager.create_splitter(Qt.Vertical)
        self.v_splitter_top.addWidget(self.sector_8)
        self.v_splitter_top.addWidget(self.lower_area)

        self.main_layout.addWidget(self.v_splitter_top)

        # Устанавливаем начальный режим (выбор коек) сразу, чтобы не было "вспышки" секторов карты
        self.selection_stack.setCurrentIndex(1)
        self.sector_1b_stack.setCurrentIndex(1)
        self.current_mode = "beds"
        self._apply_w1_beds_sector_visibility(refresh_w1a=False)
        QTimer.singleShot(0, lambda: self.selection_mode_changed.emit("beds"))

        # Ленивая инициализация менеджера 1а/5 только при открытии карты.
        self.nurse_orders_manager = None

        # Настройка сигналов
        self.sector_2b.tab_changed.connect(self.set_active_tab)

        # Безопасный запуск логики через таймер
        QTimer.singleShot(100, self._safe_init)

    def _safe_init(self):
        """Инициализация без риска удаления C++ объектов."""
        try:
            self.vitals_stack.setCurrentIndex(0)
            self.sector_7a_stack.setCurrentIndex(0)
            self.sector_7b_stack.setCurrentIndex(0)
            self.apply_splitter_locking()
            self._fix_timer.start(200)
        except: pass

    def apply_splitter_locking(self):
        SplitterManager.apply_locking(self)
        try:
            # right_splitter теперь управляет правой колонкой, а не right_area
            if hasattr(self, 'right_splitter'):
                h = self.right_splitter.handle(2)
                if h: h.setVisible(False)
        except: pass

    def set_plan_card_mode(self, enabled: bool):
        self._plan_card_mode = bool(enabled)
        sector_2b = getattr(self, "sector_2b", None)
        if sector_2b is None or not hasattr(sector_2b, "set_tab_available"):
            return
        sector_2b.set_tab_available("Движение", not self._plan_card_mode)
        if not self._plan_card_mode:
            return
        if hasattr(sector_2b, "current_tab_name") and sector_2b.current_tab_name() == "Движение":
            fallback_tab = (
                sector_2b.first_available_tab_name()
                if hasattr(sector_2b, "first_available_tab_name")
                else "Витальные функции"
            )
            if fallback_tab and fallback_tab != "Движение":
                self.set_active_tab(fallback_tab, source="refresh")

    def _doctor_7b_target_height(self):
        min_h = int(getattr(self, "_doctor_7b_min_height", 160))
        if not hasattr(self, "content_splitter"):
            return min_h

        content_h = int(self.content_splitter.height() or 0)
        if content_h <= 0:
            return min_h

        top_h = int(self.sector_3_4_container.height() or 0)
        if top_h <= 0:
            top_h = int(
                self.sector_3_4_container.minimumHeight()
                or self.sector_3_4_container.sizeHint().height()
                or 0
            )

        wrapper_layout = self.sector_3_4_wrapper.layout()
        vertical_margins = 0
        if wrapper_layout is not None:
            margins = wrapper_layout.contentsMargins()
            vertical_margins = margins.top() + margins.bottom()

        return max(min_h, content_h - top_h - vertical_margins)

    def _apply_doctor_7b_height_lock(self):
        target_h = self._doctor_7b_target_height()
        for widget in (
            self.sector_7vit_b,
            self.sector_7bal_b,
            self.sector_7na_b,
            self.sector_7events_b,
            self.sector_7diet_b,
            self.sector_7ivl_b,
            self.sector_7proc_b,
            self.sector_7anal_b,
            self.sector_7print_b,
            self.sector_7b_stack,
            self.sector_7b_mode_stack,
        ):
            widget.setFixedHeight(target_h)
        return target_h

    def _apply_bottom_row_visibility(self, tab_name: str, *, is_orders: bool = False):
        show_bottom_row = tab_name in BOTTOM_ROW_VISIBLE_TABS
        self.bottom_row.setVisible(show_bottom_row)
        self.sector_7b_mode_stack.setCurrentIndex(0 if is_orders else 1)
        return show_bottom_row

    def sync_bottom_row_visibility_to_current_tab(self):
        tab_name = "Витальные функции"
        if hasattr(self, "sector_2b") and hasattr(self.sector_2b, "current_tab_name"):
            tab_name = self.sector_2b.current_tab_name() or tab_name
        return self._apply_bottom_row_visibility(tab_name, is_orders=(tab_name == "Назначения"))

    def _post_restore_fix(self):
        try:
            # Установка пропорций сплиттеров (только если мы в режиме карты)
            if self.selection_stack.currentIndex() == 0:
                self._apply_doctor_7b_height_lock()
                # Фиксируем левую колонку: 250px для секторов 1a/1b
                if hasattr(self, 'lower_area'):
                    self.lower_area.setSizes([250, self.width() - 250])
                    
                content_w = max(1, int(self.content_splitter.width() or self.width() - 250))
                left_w = max(1, content_w - 230)
                self.mid_row.setSizes([left_w, 230])
                self.sector_3_4_container.setSizes([186, 204, 65])
                left_h = max(
                    1,
                    int(
                        self.left_content_splitter.height()
                        or self.content_splitter.height()
                        or self.height()
                    ),
                )
                if self.bottom_row.isVisible():
                    self.left_content_splitter.setSizes([
                        max(1, left_h - self._doctor_7b_min_height),
                        self._doctor_7b_min_height,
                    ])
                    bottom_w = max(1, int(self.bottom_row.width() or left_w))
                    bottom_equal = max(1, bottom_w // 3)
                    self.bottom_row.setSizes([bottom_equal, bottom_equal, bottom_equal])
                else:
                    self.left_content_splitter.setSizes([left_h, 0])
                
                # Принудительное выравнивание ширины 2b_g и 2b_v во вкладке баланса
                if self.balance_top_splitter is not None:
                    available_w = left_w
                    w2b = int(available_w * 0.4)
                    w2d = available_w - (w2b * 2)
                    self.balance_top_splitter.setSizes([w2b, w2b, w2d])
        except: pass

    def _ensure_ivl_tab_initialized(self):
        if self._ivl_initialized:
            return
        from ..rem_card_sectors.sector_ivl import SectorIvl
        self.sector_ivl = SectorIvl()
        self._ivl_layout.addWidget(self.sector_ivl)
        self._ivl_initialized = True

    def _ensure_proc_tab_initialized(self):
        if self._proc_initialized:
            return
        from ..rem_card_sectors.sector_proc import SectorProc
        self.sector_proc = SectorProc()
        self._proc_layout.addWidget(self.sector_proc)
        self._proc_initialized = True

    def _ensure_anal_tab_initialized(self):
        if self._anal_initialized:
            return
        from ..rem_card_sectors.sector_anal import SectorAnal
        self.sector_anal = SectorAnal()
        self._anal_layout.addWidget(self.sector_anal)
        self._anal_initialized = True

    def _ensure_print_tab_initialized(self):
        if self._print_initialized:
            return
        from ..rem_card_sectors.sector_print import SectorPrint
        self.sector_print = SectorPrint()
        self._print_layout.addWidget(self.sector_print)
        self._print_initialized = True

    def ensure_balance_tab_initialized(self):
        if self._balance_tab_initialized:
            return

        balance_sectors = SectorFactory.create_balance_sectors()
        for name, instance in balance_sectors.items():
            setattr(self, name, instance)

        self.balance_top_splitter = SplitterManager.create_splitter(Qt.Horizontal)
        self.balance_top_splitter.addWidget(self.sector_2b_g)
        self.balance_top_splitter.addWidget(self.sector_2b_v)
        self.balance_top_splitter.setStretchFactor(0, 1)
        self.balance_top_splitter.setStretchFactor(1, 1)

        if self.sector_2d is not None:
            self.balance_top_splitter.addWidget(self.sector_2d)
            self.balance_top_splitter.setStretchFactor(2, 0)

        self.balance_tab_layout.addWidget(self.balance_top_splitter, 4)

        self._balance_grid_wrapper = QWidget()
        grid_wrapper_layout = QVBoxLayout(self._balance_grid_wrapper)
        # Match the 5 px lower inset used by the other RemCard tab surfaces.
        # A 3 px inset made the diuresis frame two pixels taller and produced
        # a visible lower-edge jump while switching tabs.
        grid_wrapper_layout.setContentsMargins(0, 0, 0, 5)
        grid_wrapper_layout.setSpacing(0)
        if self.balance_grid is not None:
            grid_wrapper_layout.addWidget(self.balance_grid)
        self.balance_tab_layout.addWidget(self._balance_grid_wrapper, 6)

        self._balance_tab_initialized = True
        self._fix_timer.start(0)

    def ensure_events_sector(self):
        if self.sector_events is not None:
            return self.sector_events
        from ..rem_card_sectors.sector_events import SectorEvents

        self.sector_events = SectorEvents()
        self.sector_events.role = self.role
        self.sector_events.snapshot_ready.connect(self._apply_movement_status)
        self.sector_events.committed_snapshot_ready.connect(self._apply_committed_bed_movement)
        for handler in self._events_status_handlers:
            self.sector_events.status_changed.connect(handler)
        self._events_status_handlers.clear()
        self._events_layout.addWidget(self.sector_events)
        if self._events_patient_context:
            self.sector_events.set_patient(*self._events_patient_context)
        if self._events_shift_context:
            self.sector_events.set_shift_context(*self._events_shift_context)
        return self.sector_events

    def register_events_status_handler(self, handler):
        if not callable(handler):
            return
        if self.sector_events is not None:
            self.sector_events.status_changed.connect(handler)
            return
        self._events_status_handlers.append(handler)

    def set_events_context(
        self,
        *,
        admission_id=None,
        status_service=None,
        shift_date=None,
        shift_start=None,
        shift_end=None,
    ):
        if admission_id is not None and status_service is not None:
            self._events_patient_context = (admission_id, status_service)
            if self.sector_events is not None:
                self.sector_events.set_patient(admission_id, status_service)
        if (
            shift_date is not None
            and shift_start is not None
            and shift_end is not None
        ):
            self._events_shift_context = (shift_date, shift_start, shift_end)
            if self.sector_events is not None:
                self.sector_events.set_shift_context(shift_date, shift_start, shift_end)

    def ensure_nurse_orders_manager(self):
        if self.nurse_orders_manager is not None:
            return self.nurse_orders_manager
        if not self.remcard_service:
            return None

        from .components.current_orders_widget import CurrentNurseOrdersWidget
        self.nurse_orders_manager = CurrentNurseOrdersWidget(
            self.remcard_service, self.sector_1a, self.sector_5
        )
        return self.nurse_orders_manager

    def ensure_orders_widget(self):
        if hasattr(self, "orders_widget") and self.orders_widget is not None:
            return self.orders_widget

        from ..doctor_view.orders_widget import OrdersWidget

        self.orders_widget = OrdersWidget(service=self.remcard_service, defer_ui=True)
        placeholder = getattr(self, "_orders_tab_placeholder", None)
        index = self.vitals_stack.indexOf(placeholder) if placeholder is not None else -1
        current_index = self.vitals_stack.currentIndex()
        if index >= 0:
            self.vitals_stack.removeWidget(placeholder)
            placeholder.deleteLater()
            self.vitals_stack.insertWidget(index, self.orders_widget)
            if current_index == index:
                self.vitals_stack.setCurrentIndex(index)
        else:
            self.vitals_stack.addWidget(self.orders_widget)

        self.sector_7na_b.templates_requested.connect(self.orders_widget.open_template_dialog)
        return self.orders_widget

    def _refresh_beds_async(self):
        if hasattr(self, 'beds_selection_widget'):
            self.beds_selection_widget.remcard_service = self.remcard_service
            self.beds_selection_widget.refresh(queue_if_running=False)

    def _ensure_journal_widget(self):
        if self.journal_widget is not None:
            return self.journal_widget

        if not self.remcard_service:
            return None
        from rem_card.ui.patient_bed_management.management_widget import PatientBedManagementWidget
        from rem_card.ui.shared.w1_bed_sync import bind_admission_commits

        db_manager = self.remcard_service.orders_dao.db
        self.journal_widget = PatientBedManagementWidget.create(
            db_manager,
            data_service=getattr(self.remcard_service, "data_service", None),
            parent=self.journal_view,
        )
        self._journal_layout.addWidget(self.journal_widget)
        bind_admission_commits(self.journal_widget, self.beds_selection_widget)
        return self.journal_widget

    def prewarm_journal_widget(self):
        if self.journal_widget is not None:
            return self.journal_widget

        updates_were_enabled = self.updatesEnabled()
        if updates_were_enabled:
            self.setUpdatesEnabled(False)
        try:
            return self._ensure_journal_widget()
        finally:
            if updates_were_enabled:
                self.setUpdatesEnabled(True)

    def _refresh_archive_if_needed(self, force: bool = False, *, reset_page: bool = False):
        if not getattr(self, "archive_widget", None):
            return
        if hasattr(self, "selection_stack") and self.selection_stack.currentIndex() != 2:
            return
        if force or not getattr(self.archive_widget, "all_archived_patients", None):
            self.archive_widget.load_data(reset_page=reset_page)
            self._archive_last_change_id = max(self._archive_last_change_id, 0)

    def _w1_display_flags(self) -> tuple[bool, bool]:
        try:
            payload = DisplaySettingsStorage().load()
            return (
                w1a_upcoming_orders_enabled(payload, "doctor"),
                w1b_lower_sector_enabled(payload, "doctor"),
            )
        except Exception:
            return True, True

    def _ensure_sector_w1c(self):
        if getattr(self, "sector_w1c", None) is None:
            from ..rem_card_sectors.sector_w1c import SectorW1c

            self.sector_w1c = SectorW1c()
            self.sector_1a_stack.addWidget(self.sector_w1c)
        return self.sector_w1c

    def _apply_w1_beds_sector_visibility(self, *, refresh_w1a: bool = True):
        if not hasattr(self, "sector_1a_stack") or not hasattr(self, "sector_1b_stack"):
            return

        w1a_enabled, w1b_enabled = self._w1_display_flags()
        use_w1c = not w1a_enabled and not w1b_enabled

        if hasattr(self, "sector_w1a"):
            self.sector_w1a.apply_display_settings()
        if hasattr(self, "sector_w1b"):
            self.sector_w1b.apply_display_settings()

        if use_w1c:
            self.sector_1a_stack.setCurrentWidget(self._ensure_sector_w1c())
        else:
            self.sector_1a_stack.setCurrentWidget(self.sector_w1a)
            if refresh_w1a and w1a_enabled:
                self.sector_w1a.refresh_data()

        self.sector_1b_stack.setCurrentIndex(1)
        self.left_column.updateGeometry()
        self.left_column.update()

    def apply_display_settings(self):
        if getattr(self, "current_mode", None) in ("beds", "patient_bed_management"):
            self._apply_w1_beds_sector_visibility(refresh_w1a=False)

    def set_patient_selection_mode(self, mode):
        """Переключает режимы: 'card', 'beds', 'archive', 'admin', 'patient_bed_management'."""
        if not hasattr(self, 'selection_stack'): return
        
        if mode == "beds":
            already_beds = (
                getattr(self, "current_mode", None) == "beds"
                and hasattr(self, "selection_stack")
                and self.selection_stack.currentIndex() == 1
            )
            from ...app.logger import logger
            logger.debug(f"Switching to 'beds' mode, remcard_service exists: {self.remcard_service is not None}")
            self.selection_stack.setCurrentIndex(1)
            
            # W1a/W1b сами управляют рамками и внешними отступами.
            # Лишний отступ колонки смещает W1a относительно эталонного 1a.
            if hasattr(self, 'l_layout'):
                self.l_layout.setContentsMargins(0, 0, 0, 0)
            
            self._apply_w1_beds_sector_visibility(refresh_w1a=not already_beds)
            
            if already_beds:
                logger.debug("Skipping beds_selection_widget.refresh(): beds mode is already active")
            elif hasattr(self, 'beds_selection_widget') and self.beds_selection_widget is not None:
                logger.debug("Scheduling beds_selection_widget.refresh()")
                QTimer.singleShot(0, self._refresh_beds_async)
            else:
                logger.warning("BedsSelectionWidget is not initialized!")
            self.sector_1b.setEnabled(False)
            self.current_mode = "beds"
            self.selection_mode_changed.emit("beds")
        elif mode == "archive":
            loading_key = show_app_loading(
                self,
                "Загрузка архива...",
                key=f"doctor-mode:{id(self)}",
                auto_hide_ms=8000,
                process_events=True,
            )
            try:
                if self.archive_widget is None and self.patient_service:
                    from ..archive_center.archive_main_widget import ArchiveMainWidget

                    role_text = str(getattr(self, "role", "") or "").lower()
                    allow_archive_edit = "врач" in role_text or "doctor" in role_text
                    self.archive_widget = ArchiveMainWidget(
                        self.patient_service,
                        remcard_service=self.remcard_service,
                        role="doctor" if allow_archive_edit else "nurse",
                        allow_edit=allow_archive_edit,
                        operblock_service=self.operblock_service,
                    )
                    self._archive_layout.addWidget(self.archive_widget)
                self.selection_stack.setCurrentIndex(2)
                self._refresh_archive_if_needed(force=True, reset_page=True)
                self.sector_1b.setEnabled(False)
                self.current_mode = "archive"
                self.selection_mode_changed.emit("archive")
            finally:
                if loading_key:
                    hide_app_loading(self, loading_key, delay_ms=350)
        elif mode == "admin":
            loading_key = show_app_loading(
                self,
                "Открытие настроек...",
                key=f"doctor-mode:{id(self)}",
                auto_hide_ms=8000,
                process_events=True,
            )
            try:
                if self.admin_widget is None:
                    from ..admin_view.admin_main_widget import AdminMainWidget

                    self.admin_widget = AdminMainWidget(service=self.remcard_service, role="doctor")
                    self._admin_layout.addWidget(self.admin_widget)
                self.selection_stack.setCurrentIndex(3)
                self.sector_1b.setEnabled(False)
                self.current_mode = "admin"
                self.selection_mode_changed.emit("admin")
            finally:
                if loading_key:
                    hide_app_loading(self, loading_key, delay_ms=350)
        elif mode in ("patient_bed_management", "journal"):
            loading_key = show_app_loading(
                self,
                "Открытие журнала пациентов...",
                key=f"doctor-mode:{id(self)}",
                auto_hide_ms=8000,
                process_events=True,
            )
            try:
                if self._ensure_journal_widget() is None:
                    return
                self.selection_stack.setCurrentIndex(4)

                if hasattr(self, 'l_layout'):
                    self.l_layout.setContentsMargins(0, 0, 0, 0)
                self._apply_w1_beds_sector_visibility()
                self.sector_1b.setEnabled(False)

                if hasattr(self.journal_widget, "refresh_bed_statuses"):
                    QTimer.singleShot(0, self.journal_widget.refresh_bed_statuses)

                self.current_mode = "patient_bed_management"
                self.selection_mode_changed.emit("patient_bed_management")
            finally:
                if loading_key:
                    hide_app_loading(self, loading_key, delay_ms=350)
        else: # card
            loading_key = None
            if not self._first_card_mode_switch_done:
                loading_key = show_app_loading(
                    self,
                    "Открытие карты пациента...",
                    key=f"doctor-mode:{id(self)}",
                    auto_hide_ms=8000,
                    process_events=True,
                )
            # Безмерцательное переключение в карту:
            # первый вход выполняем полностью "под капотом", включая отложенный fix,
            # и только после этого включаем перерисовку.
            is_first_card_switch = not self._first_card_mode_switch_done
            self.setUpdatesEnabled(False)
            try:
                self.selection_stack.setCurrentIndex(0)
                self.ensure_nurse_orders_manager()

                # Сбрасываем отступы левой колонки для режима карты
                if hasattr(self, 'l_layout'):
                    self.l_layout.setContentsMargins(0, 0, 0, 0)

                # Показываем активные секторы 1а и 1б
                if hasattr(self, 'sector_1a_stack'):
                    self.sector_1a_stack.setCurrentIndex(0)
                if hasattr(self, 'sector_1b_stack'):
                    self.sector_1b_stack.setCurrentIndex(0)

                self.sector_1b.setEnabled(True)
                self.sync_bottom_row_visibility_to_current_tab()
                self._post_restore_fix()
            except Exception:
                self.setUpdatesEnabled(True)
                self.updateGeometry()
                self.update()
                if loading_key:
                    hide_app_loading(self, loading_key, delay_ms=350)
                raise

            if is_first_card_switch:
                def _finish_first_card_switch():
                    try:
                        self._post_restore_fix()
                    finally:
                        self._first_card_mode_switch_done = True
                        self.setUpdatesEnabled(True)
                        self.updateGeometry()
                        self.update()

                QTimer.singleShot(0, _finish_first_card_switch)
            else:
                self.setUpdatesEnabled(True)
                self.updateGeometry()
                self.update()
                # Страховочный проход после цикла событий.
                QTimer.singleShot(0, self._post_restore_fix)
            self.current_mode = "card"
            self.selection_mode_changed.emit("card")
            if loading_key:
                hide_app_loading(self, loading_key, delay_ms=450)

    def refresh_current_status(self):
        """Обновляет отображение текущего статуса во всех связанных виджетах."""
        if not hasattr(self, 'patient_status_service') or not hasattr(self, 'sector_4b'):
            return
            
        # Пытаемся получить текущий admission_id из секторов, если он не задан в менеджере
        adm_id = getattr(self, 'current_admission_id', None)
        if not adm_id: return
        
        self.ensure_events_sector().refresh(force=True)

    def _apply_movement_status(self, snapshot):
        if snapshot.get("admission_id") != getattr(self, "current_admission_id", None):
            return
        self.set_current_status_dto(snapshot.get("current_status"))

    def _apply_committed_bed_movement(self, snapshot):
        from .w1_bed_sync import show_committed_movement

        show_committed_movement(self.beds_selection_widget, snapshot)

    def set_current_status_dto(self, status_dto):
        self._current_status_dto = status_dto
        # None is a valid loaded result for a newly admitted patient.
        # Keep its owner so switching patients cannot reuse another status.
        self._current_status_admission_id = self.current_admission_id
        if hasattr(self, "sector_4b"):
            self.sector_4b.update_status(status_dto)

    def _cancel_ivl_edit_for_tab_navigation(self, source):
        if source == "click":
            sector_ivl = getattr(self, "sector_ivl", None)
            if sector_ivl is not None and hasattr(sector_ivl, "cancel_event_edit"):
                sector_ivl.cancel_event_edit()

    def set_active_tab(self, tab_name, *, source: str = "click"):
        started = time.perf_counter()
        requested_tab_name = tab_name
        admission_id = getattr(self, 'current_admission_id', None)
        normalized_source = str(source or "click").strip().lower() or "click"
        if normalized_source not in {"click", "cache", "refresh"}:
            normalized_source = "refresh"
        mark_foreground_activity(
            _tab_foreground_activity_name(requested_tab_name),
            admission_id=admission_id,
            source=normalized_source,
            ttl_sec=TAB_FOREGROUND_ACTIVITY_TTL_SEC,
            tab_name=str(requested_tab_name or ""),
            role="doctor",
        )

        record_metric(
            "set_active_tab_start",
            1,
            admission_id=admission_id,
            tab_name=str(requested_tab_name or ""),
            source=normalized_source,
        )
        logger.info(
            "[TabPerf] set_active_tab_start admission_id=%s tab=%s source=%s",
            admission_id,
            requested_tab_name,
            normalized_source,
        )

        def _record_set_active_tab_end(status: str, resolved_tab):
            elapsed_ms = (time.perf_counter() - started) * 1000.0
            is_orders = int(str(resolved_tab or "") == "Назначения")
            record_metric(
                "set_active_tab_end",
                round(elapsed_ms, 3),
                admission_id=admission_id,
                tab_name=str(resolved_tab or ""),
                requested_tab_name=str(requested_tab_name or ""),
                source=normalized_source,
                status=str(status or "unknown"),
                is_orders=is_orders,
            )
            logger.info(
                "[TabPerf] set_active_tab_end admission_id=%s tab=%s requested_tab=%s source=%s status=%s elapsed_ms=%.2f",
                admission_id,
                resolved_tab,
                requested_tab_name,
                normalized_source,
                status,
                elapsed_ms,
            )

        if not hasattr(self, 'vitals_stack'):
            _record_set_active_tab_end("missing_stack", tab_name)
            return tab_name
        self._cancel_ivl_edit_for_tab_navigation(normalized_source)
        loading_key = None
        if normalized_source == "click" and tab_name != "Назначения":
            loading_key = show_app_loading(
                self,
                f"Открытие вкладки: {tab_name}",
                key=f"doctor-tab:{id(self)}",
                auto_hide_ms=5000,
                process_events=True,
            )
        try:
            tab_name = "Движение" if tab_name == "События" else tab_name
            tab_name = "Диета" if tab_name == "Пероральное питание" else tab_name
            if hasattr(self, "sector_2b"):
                if hasattr(self.sector_2b, "is_tab_available"):
                    tab_available = self.sector_2b.is_tab_available(tab_name)
                    fallback_tab = (
                        self.sector_2b.first_available_tab_name()
                        if hasattr(self.sector_2b, "first_available_tab_name")
                        else ""
                    )
                elif hasattr(self.sector_2b, "is_tab_visible"):
                    tab_available = self.sector_2b.is_tab_visible(tab_name)
                    fallback_tab = self.sector_2b.first_visible_tab_name()
                else:
                    tab_available = True
                    fallback_tab = ""
                if not tab_available:
                    tab_name = fallback_tab
                if hasattr(self.sector_2b, "select_tab"):
                    self.sector_2b.select_tab(tab_name, emit=False)

            is_orders = (tab_name == "Назначения")
            updates_enabled = self.updatesEnabled()
            if updates_enabled:
                self.setUpdatesEnabled(False)
            try:
                # Всегда 240px
                self.sector_3_4_wrapper.setFixedWidth(240)
                self.sector_3_4_wrapper.setVisible(True)
                self._apply_bottom_row_visibility(tab_name, is_orders=is_orders)
                self.sector_3_4_spacer.show()

                if is_orders:
                    self.ensure_orders_widget()
                    self.vitals_stack.setCurrentIndex(1)
                elif tab_name == "Витальные функции":
                    self.vitals_stack.setCurrentIndex(0)
                    self.sector_7a_stack.setCurrentIndex(0)
                    self.sector_7b_stack.setCurrentIndex(0)
                elif tab_name == "Баланс жидкости":
                    self.ensure_balance_tab_initialized()
                    self.vitals_stack.setCurrentIndex(2)
                    self.sector_7a_stack.setCurrentIndex(1)
                    self.sector_7b_stack.setCurrentIndex(1)
                elif tab_name in ("Движение", "События"):
                    self.ensure_events_sector()
                    self.vitals_stack.setCurrentIndex(3)
                    self.sector_7a_stack.setCurrentIndex(0)
                    self.sector_7b_stack.setCurrentIndex(2)
                elif tab_name == "ИВЛ":
                    self._ensure_ivl_tab_initialized()
                    self.vitals_stack.setCurrentIndex(4)
                    self.sector_7a_stack.setCurrentIndex(0)
                    self.sector_7b_stack.setCurrentIndex(3)
                elif tab_name == "Процедуры":
                    self._ensure_proc_tab_initialized()
                    self.vitals_stack.setCurrentIndex(5)
                    self.sector_7a_stack.setCurrentIndex(0)
                    self.sector_7b_stack.setCurrentIndex(4)
                    if hasattr(self, 'sector_proc') and hasattr(self.sector_proc, 'refresh'):
                        self.sector_proc.refresh()
                elif tab_name == "Анализы":
                    self._ensure_anal_tab_initialized()
                    self.vitals_stack.setCurrentIndex(6)
                    self.sector_7a_stack.setCurrentIndex(0)
                    self.sector_7b_stack.setCurrentIndex(5)
                    if hasattr(self, 'sector_anal'):
                        if (
                            hasattr(self.sector_anal, 'set_context')
                            and self.remcard_service is not None
                            and admission_id is not None
                            and self.current_date is not None
                        ):
                            self.sector_anal.set_context(self.remcard_service, admission_id, self.current_date)
                        elif hasattr(self.sector_anal, 'refresh'):
                            self.sector_anal.refresh()
                elif tab_name == "Печать":
                    self._ensure_print_tab_initialized()
                    self.vitals_stack.setCurrentIndex(7)
                    self.sector_7a_stack.setCurrentIndex(0)
                    self.sector_7b_stack.setCurrentIndex(6)
                    if hasattr(self, 'sector_print') and hasattr(self.sector_print, 'refresh'):
                        self.sector_print.refresh()
                elif tab_name == "Диета":
                    self.vitals_stack.setCurrentIndex(8)
                    self.sector_7a_stack.setCurrentIndex(0)
                    self.sector_7b_stack.setCurrentWidget(self.sector_7diet_b)

                self._fix_timer.stop()
                self._post_restore_fix()
            finally:
                if updates_enabled:
                    self.setUpdatesEnabled(True)
                    self.updateGeometry()
                    self.update()
            _record_set_active_tab_end("ok", tab_name)
            return tab_name
        except Exception as exc:
            _record_set_active_tab_end("error", tab_name)
            logger.warning("Не удалось переключить вкладку РЕМ карты врача на %s: %s", tab_name, exc, exc_info=True)
            return tab_name
        finally:
            if loading_key:
                hide_app_loading(self, loading_key, delay_ms=350)
