from rem_card.ui.styles.theme_runtime import set_widget_style, style_tokens
from PySide6.QtWidgets import (QTableWidget, QTableWidgetItem, QHeaderView, QAbstractItemView)
from PySide6.QtCore import Qt, Signal, QTimer
from PySide6.QtGui import QColor, QPainter, QPen
from datetime import datetime
from rem_card.ui.styles.sector_styles import build_balance_grid_style

class BalanceGridWidget(QTableWidget):
    """Почасовая сетка для отображения и выбора ячеек баланса выведения."""
    cell_selected = Signal(int, int) # row_idx, hour (0-23)

    def __init__(self, parent=None):
        super().__init__(5, 24, parent)
        self.rows_map = ["urine", "drain_output", "ng_output", "stool", "other_output"]
        self.row_labels = ["Диурез", "Дренажи", "ЖКТ (зонд)", "Рвота", "Другое"]
        self.now_line_color = QColor(255, 165, 0, 180) # Оранжевый (с прозрачностью)
        
        self.setup_ui()
        
        # Таймер для обновления маркера "Сейчас"
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.viewport().update)
        self.timer.start(60000) # Раз в минуту

    def setup_ui(self):
        self.setHorizontalHeaderLabels([f"{h:02d}" for h in range(8, 24)] + [f"{h:02d}" for h in range(0, 8)])
        self.setVerticalHeaderLabels(self.row_labels)
        
        header = self.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.Stretch)
        
        v_header = self.verticalHeader()
        v_header.setSectionResizeMode(QHeaderView.Stretch)
        set_widget_style(v_header, "font-weight: bold;")

        self.setSelectionMode(QAbstractItemView.SingleSelection)
        self.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.setFocusPolicy(Qt.NoFocus)
        
        set_widget_style(self, build_balance_grid_style(style_tokens()))

        self.cellClicked.connect(self._on_cell_clicked)

    def paintEvent(self, event):
        # Сначала стандартная отрисовка таблицы
        super().paintEvent(event)
        
        # Рисуем линию "Сейчас" поверх содержимого
        painter = QPainter(self.viewport())
        painter.setRenderHint(QPainter.Antialiasing, True)
        
        now = datetime.now()
        hour = now.hour
        minute = now.minute
        
        # Рассчитываем колонку: сетка начинается с 08:00
        # Колонки 0..15 соответствуют 08..23
        # Колонки 16..23 соответствуют 00..07
        if hour >= 8:
            col = hour - 8
        else:
            col = hour + 16
            
        # Получаем прямоугольник текущей колонки
        # Мы рисуем линию через все строки, поэтому берем ширину из колонки, а высоту из вьюпорта
        if col < self.columnCount():
            rect = self.visualRect(self.model().index(0, col))
            if rect.isValid():
                # Рассчитываем X внутри колонки
                pos_x = rect.left() + int(rect.width() * (minute / 60.0))
                
                # Рисуем оранжевую линию
                painter.setPen(QPen(self.now_line_color, 2))
                painter.drawLine(pos_x, 0, pos_x, self.viewport().height())
        
        painter.end()

    def _on_cell_clicked(self, row, col):
        # Преобразуем индекс колонки (0-23) в реальный час (8-7)
        hour = (col + 8) % 24
        self.cell_selected.emit(row, hour)

    def update_data(self, hourly_data):
        """
        Обновляет значения в сетке с сохранением текущего выделения.
        hourly_data: dict { hour: { 'urine': val, ... } }
        """
        # 1. Запоминаем текущую выбранную ячейку
        curr_row = self.currentRow()
        curr_col = self.currentColumn()
        
        # Блокируем сигналы на время обновления, чтобы не вызывать лишних событий cell_selected
        self.blockSignals(True)
        
        # 2. Умное обновление данных без clearContents()
        for col in range(24):
            hour = (col + 8) % 24
            self._apply_column(col, hourly_data.get(hour, {}))

        # 3. Восстанавливаем выделение
        if curr_row >= 0 and curr_col >= 0:
            self.setCurrentCell(curr_row, curr_col)
            
        self.blockSignals(False)

    def update_hour(self, hour, values):
        previously_blocked = self.blockSignals(True)
        try:
            self._apply_column((hour - 8) % 24, values)
        finally:
            self.blockSignals(previously_blocked)

    def _apply_column(self, column, values):
        for row, key in enumerate(self.rows_map):
            value = values.get(key, 0)
            text = str(int(value)) if value > 0 else ""
            item = self.item(row, column)
            if item is None:
                item = QTableWidgetItem(text)
                item.setTextAlignment(Qt.AlignCenter)
                self.setItem(row, column, item)
            elif item.text() != text:
                item.setText(text)
                    
    def get_selected_info(self):
        """Возвращает (row_key, hour, current_value) для выделенной ячейки."""
        items = self.selectedItems()
        if items:
            item = items[0]
            row = item.row()
            col = item.column()
        else:
            row = self.currentRow()
            col = self.currentColumn()
            if row < 0 or col < 0:
                return None, None, 0
        hour = (col + 8) % 24
        row_key = self.rows_map[row]
        
        try:
            item = self.item(row, col)
            val = int(item.text()) if item and item.text() else 0
        except:
            val = 0
            
        return row_key, hour, val
