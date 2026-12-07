"""Native dialogs for the startup announcement and its shared settings."""

from dataclasses import replace
from html import escape
from pathlib import Path

from PySide6.QtCore import QDate, QLocale, QPoint, QRectF, Qt, Signal
from PySide6.QtGui import (
    QColor, QFont, QIcon, QLinearGradient, QPainter, QPainterPath, QPalette, QPen, QPixmap,
    QTextCharFormat, QTextCursor, QTextOption,
)
from PySide6.QtWidgets import (
    QAbstractSpinBox,
    QCalendarWidget,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QStyle,
    QStyleOptionButton,
    QTextBrowser,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from rem_card.app.paths import get_icon_dir
from rem_card.services.settings.startup_announcement import MAX_DETAIL_LENGTH
from rem_card.ui.shared.base_dialog import BaseStyledDialog
from rem_card.ui.shared.unified_chrome import HeartMark
from rem_card.ui.styles.theme_presets import build_tokens
from rem_card.ui.styles.theme_runtime import current_mode


_RU = QLocale(QLocale.Language.Russian, QLocale.Country.Russia)


def _apply_announcement_style(widget, theme):
    widget.setFont(QFont("Segoe UI", 10))
    colors = build_tokens("remcard_" + theme, theme)
    light = theme == "light"
    accent = colors["button.neutral.border"] if light else colors["button.accent.bg"]
    hover = "#064991" if light else colors["button.accent.hover"]
    pressed = "#073b72" if light else "#77a7ec"
    on_accent = colors["button.accent.text"]
    tint = "#f0f8ff" if light else "#1a344f"
    edge = "#8eb9e1" if light else "#547fa7"
    focus = "#175d98" if theme == "light" else "#8ab8ff"
    error = "#a12527" if theme == "light" else "#ffaca8"

    palette = widget.palette()
    for role, name in (
        (QPalette.Window, "surface.window"),
        (QPalette.WindowText, "text.primary"),
        (QPalette.Base, "field.bg"),
        (QPalette.AlternateBase, "surface.subtle"),
        (QPalette.Text, "field.text"),
        (QPalette.Button, "surface.card"),
        (QPalette.ButtonText, "text.primary"),
    ):
        palette.setColor(role, QColor(colors[name]))
    palette.setColor(QPalette.Highlight, QColor(accent))
    palette.setColor(QPalette.HighlightedText, QColor(on_accent))
    widget.setPalette(palette)
    widget.setStyleSheet(f"""
        QLabel, QCheckBox {{
            color: {colors['text.primary']}; background: transparent; font-size: 15px;
        }}
        QLabel#AnnouncementHeading {{
            font-size: 25px; font-weight: 700;
        }}
        QLabel#AnnouncementBrand {{
            font-size: 17px; font-weight: 700;
        }}
        QFrame#AnnouncementRule {{
            background: {edge}; border: 0;
        }}
        QLabel#AnnouncementHint {{
            color: {colors['text.secondary']}; font-size: 13px;
        }}
        QLabel#AnnouncementError {{
            color: {error}; font-size: 14px;
        }}
        QTextBrowser#AnnouncementMessage {{
            color: {colors['text.primary']}; background: {tint};
            border: 1px solid {edge}; border-radius: 16px; padding: 23px;
        }}
        QPlainTextEdit, QLineEdit {{
            color: {colors['field.text']}; background: {colors['field.bg']};
            border: 1px solid {colors['border.default']}; border-radius: 8px;
            padding: 8px; font-size: 15px;
        }}
        QPlainTextEdit QScrollBar:vertical, QTextBrowser QScrollBar:vertical {{
            background: transparent; width: 10px; margin: 0;
        }}
        QPlainTextEdit QScrollBar::handle:vertical, QTextBrowser QScrollBar::handle:vertical {{
            background: {edge}; min-height: 24px; border: 2px solid transparent;
            border-radius: 5px;
        }}
        QPlainTextEdit QScrollBar::add-line:vertical, QPlainTextEdit QScrollBar::sub-line:vertical,
        QTextBrowser QScrollBar::add-line:vertical, QTextBrowser QScrollBar::sub-line:vertical {{
            height: 0;
        }}
        QPlainTextEdit QScrollBar::add-page:vertical, QPlainTextEdit QScrollBar::sub-page:vertical,
        QTextBrowser QScrollBar::add-page:vertical, QTextBrowser QScrollBar::sub-page:vertical {{
            background: transparent;
        }}
        QFrame#AnnouncementCalendarPopup, QCalendarWidget QMenu {{
            background: {colors['surface.card']}; color: {colors['text.primary']};
            border: 1px solid {edge}; border-radius: 8px;
        }}
        QCalendarWidget QWidget#qt_calendar_navigationbar {{
            background: {tint};
        }}
        QCalendarWidget QToolButton, QCalendarWidget QSpinBox {{
            background: {tint}; color: {colors['text.primary']};
            border: none; padding: 4px; font-size: 14px;
        }}
        QCalendarWidget QSpinBox {{
            selection-background-color: {accent}; selection-color: {on_accent};
        }}
        QCalendarWidget QToolButton#qt_calendar_prevmonth,
        QCalendarWidget QToolButton#qt_calendar_nextmonth {{
            font-size: 22px; padding: 0;
        }}
        QCalendarWidget QToolButton:hover, QCalendarWidget QMenu::item:selected {{
            background: {colors['surface.hover']};
        }}
        QCalendarWidget QAbstractItemView {{
            background: {colors['surface.card']}; color: {colors['text.primary']};
            selection-background-color: {accent}; selection-color: {on_accent};
            alternate-background-color: {tint}; outline: none;
        }}
        QPushButton {{
            color: {colors['text.primary']}; background: {colors['surface.card']};
            border: 1px solid {colors['border.default']}; border-radius: 9px;
            padding: 7px 15px; font-size: 15px;
        }}
        QPushButton:hover {{ background: {colors['surface.hover']}; }}
        QPushButton:pressed {{ background: {colors['surface.pressed']}; }}
        QPushButton#AnnouncementPrimary {{
            color: {on_accent}; background: {accent};
            border-color: {accent}; font-weight: 600;
        }}
        QPushButton#AnnouncementPrimary:hover {{ background: {hover}; }}
        QPushButton#AnnouncementPrimary:pressed {{ background: {pressed}; }}
        QPushButton#AnnouncementClose {{
            background: {colors['surface.card']}; color: {colors['text.secondary']};
            border: 1px solid transparent; border-radius: 16px;
            font-size: 22px; padding: 0;
        }}
        QPushButton#AnnouncementClose:hover, QPushButton#AnnouncementDate:hover {{
            border-color: {edge}; background: {tint};
        }}
        QPushButton#AnnouncementDate {{ padding-right: 28px; }}
        QPushButton:disabled, QPushButton#AnnouncementPrimary:disabled {{
            color: {colors['text.secondary']}; background: {colors['surface.subtle']};
            border-color: {colors['border.subtle']};
        }}
        QCheckBox {{ border: 1px solid transparent; padding: 3px; spacing: 7px; }}
        QCheckBox#AnnouncementSuppress {{
            background: transparent; border: 1px solid transparent; border-radius: 7px;
            padding: 7px 10px; spacing: 9px;
        }}
        QCheckBox#AnnouncementSuppress:hover, QCheckBox#AnnouncementSuppress:checked {{
            background: {colors['surface.subtle']};
        }}
        QCheckBox::indicator {{
            width: 16px; height: 16px; border: 1px solid {colors['text.secondary']};
            border-radius: 4px; background: {colors['field.bg']};
        }}
        QCheckBox::indicator:hover {{ border-color: {accent}; }}
        QCheckBox::indicator:checked {{
            border-color: {accent}; background: {accent};
        }}
        QPushButton:focus, QPushButton#AnnouncementPrimary:focus, QPushButton#AnnouncementClose:focus,
        QPushButton#AnnouncementDate:focus,
        QCheckBox:focus, QCheckBox#AnnouncementSuppress:focus, QPlainTextEdit:focus, QLineEdit:focus,
        QTextBrowser#AnnouncementMessage:focus {{
            border-color: {focus};
        }}
        QPushButton#AnnouncementPrimary:focus {{
            border: 2px solid {'#83c8fc' if light else '#214e78'};
        }}
    """)
    return colors


def _add_footer_rule(layout):
    rule = QFrame()
    rule.setObjectName("AnnouncementRule")
    rule.setFixedHeight(1)
    layout.addWidget(rule)


class _AnnouncementHeader(QWidget):
    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and self.window().windowHandle():
            self.window().windowHandle().startSystemMove()
        super().mousePressEvent(event)


class _AnnouncementWindow(QDialog):
    def __init__(self, parent, title, theme):
        super().__init__(parent)
        self.theme = theme or current_mode()
        self.setWindowTitle(title)
        self.setObjectName("StartupAnnouncementWindow")
        self.setWindowFlag(Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.colors = _apply_announcement_style(self, self.theme)
        self._shell = ("#fbfdff", "#bbcfe2", "#f7fbff", "#deefff") if self.theme == "light" else (
            "#132437", "#507397", "#254b6e", "#173450"
        )
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.header = _AnnouncementHeader()
        outer.addWidget(self.header)
        content = QWidget()
        self.layout_root = QVBoxLayout(content)
        self.layout_root.setContentsMargins(26, 20, 26, 20)
        self.layout_root.setSpacing(16)
        outer.addWidget(content, 1)

    def add_heading(self, title):
        heading = QHBoxLayout(self.header)
        heading.setContentsMargins(26, 14, 20, 14)
        heading.setSpacing(9)
        mark = HeartMark()
        mark.setProperty("entry_theme", self.theme)
        mark.setFixedSize(32, 32)
        brand = QLabel("RemCard")
        brand.setObjectName("AnnouncementBrand")
        divider = QFrame()
        divider.setObjectName("AnnouncementRule")
        divider.setFixedSize(1, 25)
        heading.addWidget(mark)
        heading.addWidget(brand)
        heading.addSpacing(7)
        heading.addWidget(divider)
        heading.addSpacing(7)
        label = QLabel(title)
        label.setObjectName("AnnouncementHeading")
        heading.addWidget(label, 1)
        self.close_button = QPushButton("×")
        self.close_button.setObjectName("AnnouncementClose")
        self.close_button.setAccessibleName("Закрыть")
        self.close_button.setFixedSize(32, 32)
        self.close_button.setAutoDefault(False)
        self.close_button.clicked.connect(self.reject)
        heading.addWidget(self.close_button)

    def paintEvent(self, event):
        fill, border, header_left, header_right = map(QColor, self._shell)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        frame = QPainterPath()
        frame.addRoundedRect(QRectF(self.rect()).adjusted(0.75, 0.75, -0.75, -0.75), 20, 20)
        painter.fillPath(frame, fill)
        painter.save()
        painter.setClipPath(frame)
        top = QRectF(self.header.geometry())
        gradient = QLinearGradient(top.topLeft(), top.topRight())
        gradient.setColorAt(0, header_left)
        gradient.setColorAt(1, header_right)
        painter.fillRect(top, gradient)
        painter.setPen(border)
        painter.drawLine(top.bottomLeft(), top.bottomRight())
        painter.restore()
        painter.strokePath(frame, QPen(border, 1.5))


class _AnnouncementIllustration(QWidget):
    def __init__(self, image):
        super().__init__()
        self.image = image
        self.setFixedSize(216, 216)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
        fitted = self.image.size().scaled(self.size(), Qt.KeepAspectRatio)
        bounds = QRectF(
            (self.width() - fitted.width()) / 2,
            (self.height() - fitted.height()) / 2,
            fitted.width(),
            fitted.height(),
        )
        clip = QPainterPath()
        clip.addRoundedRect(bounds, 12, 12)
        painter.setClipPath(clip)
        painter.drawPixmap(bounds, self.image, QRectF(self.image.rect()))


class _AnnouncementCheckBox(QCheckBox):
    def paintEvent(self, event):
        super().paintEvent(event)
        if not self.isChecked():
            return
        option = QStyleOptionButton()
        self.initStyleOption(option)
        indicator = self.style().subElementRect(QStyle.SE_CheckBoxIndicator, option, self)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(QPen(self.window().palette().color(QPalette.HighlightedText), 1.8,
                            Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        painter.translate(indicator.center())
        tick = QPainterPath()
        tick.moveTo(-4, 0)
        tick.lineTo(-1, 3)
        tick.lineTo(5, -3)
        painter.drawPath(tick)


class StartupAnnouncementDialog(_AnnouncementWindow):
    def __init__(self, parent, announcement, *, theme=None, preview=False):
        title = "RemCard · Предпросмотр объявления" if preview else "RemCard · Объявление"
        super().__init__(parent, title, theme)
        self.preview = preview
        self.add_heading("Обратите внимание")

        body = QHBoxLayout()
        body.setSpacing(20)
        assets = Path(get_icon_dir())
        image = QPixmap(str(assets / "startup_announcement_cutout.png"))
        if image.isNull():
            image = QPixmap(str(assets / "startup_announcement.jpg"))
        if not image.isNull():
            body.addWidget(_AnnouncementIllustration(image), alignment=Qt.AlignVCenter)

        self.message = QTextBrowser()
        self.message.setObjectName("AnnouncementMessage")
        self.message.setAccessibleName("Текст объявления")
        self.message.setOpenLinks(False)
        self.message.setLineWrapMode(QTextBrowser.WidgetWidth)
        self.message.setWordWrapMode(QTextOption.WrapAtWordBoundaryOrAnywhere)
        self.message.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.message.document().setDocumentMargin(0)
        self.message.setMinimumSize(250, 216)
        self.message.setHtml(self._message_html(announcement))
        body.addWidget(self.message, 1)
        self.layout_root.addLayout(body, 1)

        _add_footer_rule(self.layout_root)
        footer = QHBoxLayout()
        self.suppress = _AnnouncementCheckBox("Не показывать до 08:00")
        self.suppress.setObjectName("AnnouncementSuppress")
        self.suppress.setCursor(Qt.PointingHandCursor)
        footer.addWidget(self.suppress)
        footer.addStretch()
        self.ok_button = QPushButton("Понятно")
        self.ok_button.setObjectName("AnnouncementPrimary")
        self.ok_button.setMinimumSize(138, 42)
        self.ok_button.setDefault(True)
        self.ok_button.clicked.connect(self.accept)
        footer.addWidget(self.ok_button)
        self.layout_root.addLayout(footer)
        self.setTabOrder(self.message, self.suppress)
        self.setTabOrder(self.suppress, self.ok_button)
        self.ok_button.setFocus()

        available = self.screen().availableGeometry()
        width = min(730, available.width() - 50)
        self.resize(width, self.sizeHint().height())
        # Measure with the real viewport width so ordinary content needs no scrollbar.
        self.layout_root.activate()
        self.message.document().setTextWidth(self.message.viewport().width())
        content_height = int(self.message.document().size().height()) + 50
        self.resize(width, min(
            self.height() + max(0, content_height - self.message.height()),
            available.height() - 60,
            520,
        ))

    def _message_html(self, announcement):
        title = escape(announcement.text).replace("\n", "<br>")
        details = "".join(
            f'<p style="font-size: 16px; margin: 14px 0 0 18px; text-indent: -18px;">'
            f'<span style="color: {self.palette().highlight().color().name()};">●</span>'
            f'&nbsp; {escape(line)}</p>'
            for line in (announcement.detail, announcement.extra) if line
        )
        return (
            f'<body style="color: {self.colors["text.primary"]};">'
            f'<p style="font-size: 24px; font-weight: 700; margin: 0;">{title}</p>'
            f'{details}</body>'
        )

    @property
    def hide_until_next_shift(self):
        return not self.preview and self.result() == QDialog.Accepted and self.suppress.isChecked()


class _AnnouncementDateButton(QPushButton):
    dateChanged = Signal(QDate)

    def __init__(self, value):
        super().__init__()
        self.setObjectName("AnnouncementDate")
        self.setAutoDefault(False)
        self.setMinimumWidth(128)
        self.setCursor(Qt.PointingHandCursor)
        self._date = QDate()
        self.popup = QFrame(self, Qt.Popup)
        self.popup.setObjectName("AnnouncementCalendarPopup")
        self.calendar = QCalendarWidget(self.popup)
        self.calendar.setLocale(_RU)
        self.calendar.setVerticalHeaderFormat(QCalendarWidget.NoVerticalHeader)
        self.calendar.setGridVisible(False)
        self.calendar.setDateEditEnabled(False)
        self.calendar.setMinimumDate(QDate(1, 1, 1))
        self.calendar.setMaximumDate(QDate(9999, 12, 31))
        for name, arrow in (("qt_calendar_prevmonth", "‹"), ("qt_calendar_nextmonth", "›")):
            button = self.calendar.findChild(QToolButton, name)
            if button is not None:
                button.setIcon(QIcon())
                button.setText(arrow)
                button.setFixedWidth(30)
        year_edit = self.calendar.findChild(QSpinBox)
        if year_edit is not None:
            year_edit.setButtonSymbols(QAbstractSpinBox.NoButtons)
        weekend = QTextCharFormat()
        for day in (Qt.Saturday, Qt.Sunday):
            self.calendar.setWeekdayTextFormat(day, weekend)
        popup_layout = QVBoxLayout(self.popup)
        popup_layout.setContentsMargins(6, 6, 6, 6)
        popup_layout.addWidget(self.calendar)
        self.popup.setFocusProxy(self.calendar)
        self.calendar.clicked.connect(self._select_date)
        self.calendar.activated.connect(self._select_date)
        self.clicked.connect(self._open_calendar)
        self.setDate(QDate(value.year, value.month, value.day))

    def date(self):
        return self._date

    def setDate(self, value):
        if not value.isValid():
            return
        value = max(self.calendar.minimumDate(), min(value, self.calendar.maximumDate()))
        if value == self._date:
            return
        self._date = value
        self.setText(value.toString("dd.MM.yyyy"))
        self.dateChanged.emit(value)

    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.setPen(QPen(self.palette().color(QPalette.ButtonText), 1.5,
                            Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
        painter.translate(self.width() - 15, self.height() / 2)
        arrow = QPainterPath()
        arrow.moveTo(-4, -2)
        arrow.lineTo(0, 2)
        arrow.lineTo(4, -2)
        painter.drawPath(arrow)

    def _open_calendar(self):
        self.calendar.setSelectedDate(self._date)
        self.calendar.showSelectedDate()
        self.popup.adjustSize()
        available = self.screen().availableGeometry()
        anchor = self.mapToGlobal(QPoint(0, self.height() + 4))
        x = max(available.left(), min(anchor.x(), available.right() + 1 - self.popup.width()))
        y = anchor.y()
        if y + self.popup.height() > available.bottom() + 1:
            y = max(available.top(), self.mapToGlobal(QPoint()).y() - self.popup.height() - 4)
        self.popup.move(x, y)
        self.popup.show()
        self.calendar.setFocus(Qt.PopupFocusReason)

    def _select_date(self, value):
        self.setDate(value)
        self.popup.hide()
        self.setFocus()


class StartupAnnouncementEditor(BaseStyledDialog):
    def __init__(self, parent, announcement, *, theme=None, on_save=None,
                 on_reset_suppression=None, suppressed=False):
        title = "Объявления при запуске"
        super().__init__(title, parent)
        self.setWindowTitle(title)
        self.theme = theme or current_mode()
        self.title_bar.title_label.setObjectName("DialogTitleText")
        self.close_button = self.title_bar.btn_close
        self.close_button.setObjectName("DialogCloseBtn")
        self.close_button.setText("×")
        self.close_button.setAccessibleName("Закрыть")
        self.close_button.setAutoDefault(False)
        _apply_announcement_style(self.content_widget, self.theme)
        self.layout_root = self.content_layout
        self.layout_root.setContentsMargins(26, 20, 26, 20)
        self.layout_root.setSpacing(16)
        self.announcement = announcement
        self._on_save = on_save
        self._on_reset_suppression = on_reset_suppression
        self._suppressed = suppressed
        self._saving = False

        self.fields = QWidget()
        form = QFormLayout(self.fields)
        form.setContentsMargins(0, 0, 0, 0)
        form.setHorizontalSpacing(14)
        form.setVerticalSpacing(9)
        self.enabled = _AnnouncementCheckBox("Показывать объявление")
        self.enabled.setChecked(announcement.enabled)
        self.enabled.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        form.addRow(self.enabled)

        self.text = QPlainTextEdit(announcement.text)
        self.text.setTabChangesFocus(True)
        self.text.setMinimumHeight(100)
        self.text.setMaximumHeight(124)
        self.text.setAccessibleName("Текст объявления")
        self.text.moveCursor(QTextCursor.Start)
        form.addRow("Текст объявления", self.text)

        self.detail = QLineEdit(announcement.detail)
        self.extra = QLineEdit(announcement.extra)
        for control, label in ((self.detail, "Важная деталь"), (self.extra, "Дополнительная строка")):
            control.setMaxLength(MAX_DETAIL_LENGTH)
            control.setPlaceholderText("Необязательно")
            control.setCursorPosition(0)
            form.addRow(label, control)

        self.start = _AnnouncementDateButton(announcement.start_date)
        self.end = _AnnouncementDateButton(announcement.end_date or announcement.start_date)
        self.indefinite = _AnnouncementCheckBox("Бессрочно")
        self.indefinite.setChecked(announcement.end_date is None)
        dates = QHBoxLayout()
        dates.setSpacing(8)
        for control, name in ((self.start, "С"), (self.end, "По")):
            label = QLabel(name)
            label.setBuddy(control)
            control.setAccessibleName(f"Выбрать дату. {name}")
            dates.addWidget(label)
            dates.addWidget(control)
        dates.addSpacing(6)
        dates.addWidget(self.indefinite)
        dates.addStretch()
        form.addRow("Даты смен", dates)
        self.period = QLabel()
        self.period.setObjectName("AnnouncementHint")
        self.period.setWordWrap(True)
        form.addRow("", self.period)
        self.layout_root.addWidget(self.fields)

        self.error = QLabel()
        self.error.setObjectName("AnnouncementError")
        self.error.setTextFormat(Qt.PlainText)
        self.error.setWordWrap(True)
        self.error.hide()
        self.layout_root.addWidget(self.error)

        self.reset_suppression_button = QPushButton("Сбросить скрытие")
        self.reset_suppression_button.setAutoDefault(False)
        self.reset_suppression_button.setAccessibleDescription("Снова показать объявление при запуске на этом рабочем месте")
        self.reset_suppression_button.setEnabled(suppressed and on_reset_suppression is not None)
        self.reset_suppression_button.clicked.connect(self._reset_suppression)
        self.suppression_status = QLabel("Скрыто до 08:00 на этом рабочем месте." if suppressed else "")
        self.suppression_status.setObjectName("AnnouncementHint")
        self.suppression_status.setWordWrap(True)
        reset_row = QHBoxLayout()
        reset_row.addWidget(self.reset_suppression_button)
        reset_row.addWidget(self.suppression_status, 1)
        self.layout_root.addLayout(reset_row)

        _add_footer_rule(self.layout_root)
        buttons = QDialogButtonBox()
        self.preview_button = QPushButton("Предпросмотр объявления")
        self.preview_button.setAutoDefault(False)
        self.cancel_button = buttons.addButton("Отмена", QDialogButtonBox.RejectRole)
        self.save_button = buttons.addButton("Сохранить", QDialogButtonBox.AcceptRole)
        self.save_button.setObjectName("AnnouncementPrimary")
        self.save_button.setDefault(True)
        self.preview_button.clicked.connect(self._preview)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        footer = QHBoxLayout()
        footer.addWidget(self.preview_button)
        footer.addStretch()
        footer.addWidget(buttons)
        self.layout_root.addLayout(footer)
        for control in (self.start, self.end):
            control.dateChanged.connect(self._update_period)
        self.indefinite.toggled.connect(self._update_indefinite)
        self.text.textChanged.connect(self._update_preview_button)
        self._update_indefinite()
        self._update_preview_button()
        self.enabled.setFocus()
        self.resize(min(700, self.screen().availableGeometry().width() - 50), self.sizeHint().height())

    def _update_indefinite(self):
        self.end.setEnabled(not self.indefinite.isChecked())
        self._update_period()

    def _draft(self):
        return replace(
            self.announcement,
            enabled=self.enabled.isChecked(),
            text=self.text.toPlainText().strip(),
            detail=self.detail.text().strip(),
            extra=self.extra.text().strip(),
            start_date=self.start.date().toPython(),
            end_date=None if self.indefinite.isChecked() else self.end.date().toPython(),
        )

    def _update_period(self):
        draft = self._draft()
        if draft.end_date is not None and draft.start_date > draft.end_date:
            self.period.setText("Дата окончания должна быть не раньше даты начала.")
            return
        try:
            period = f"С {draft.starts_at:%d.%m.%Y в %H:%M}"
            end = draft.ends_at
            period += f" до {end:%d.%m.%Y в %H:%M}." if end else ", бессрочно."
        except OverflowError:
            period = "Выбери более раннюю дату окончания."
        self.period.setText(period)

    def _update_preview_button(self):
        self.preview_button.setEnabled(not self._saving and bool(self.text.toPlainText().strip()))

    def _preview(self):
        dialog = StartupAnnouncementDialog(self, self._draft(), theme=self.theme, preview=True)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def _reset_suppression(self):
        if not self._on_reset_suppression():
            self.save_failed("Не удалось сбросить скрытие на этом рабочем месте.")
            return
        self._suppressed = False
        self.reset_suppression_button.setEnabled(False)
        self.error.hide()
        self.suppression_status.setText("Скрытие сброшено. Объявление появится при следующем запуске, если оно активно.")

    def _save(self):
        if self._saving:
            return
        try:
            draft = self._draft().validated()
        except ValueError as exc:
            self.save_failed(str(exc))
            return
        self.error.hide()
        self.announcement = draft
        if self._on_save is None:
            self.accept()
        else:
            self.set_saving(True)
            self._on_save(self, draft)

    def set_saving(self, saving):
        self._saving = saving
        self.close_button.setEnabled(not saving)
        self.fields.setEnabled(not saving)
        self.save_button.setEnabled(not saving)
        self.cancel_button.setEnabled(not saving)
        self.reset_suppression_button.setEnabled(not saving and self._suppressed and self._on_reset_suppression is not None)
        self.save_button.setText("Сохранение…" if saving else "Сохранить")
        self._update_preview_button()

    def save_failed(self, message):
        self.set_saving(False)
        self.error.setText(message)
        self.error.show()

    def reject(self):
        if not self._saving:
            super().reject()
