import gc
import json
import os
import threading
from datetime import datetime
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QSettings, Qt, QTimer, Signal  # noqa: E402
from PySide6.QtGui import QFont, QMouseEvent, QPalette, QWindow  # noqa: E402
from PySide6.QtTest import QTest  # noqa: E402
from PySide6.QtWidgets import (  # noqa: E402
    QApplication,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QLabel,
    QLineEdit,
    QStyle,
    QStyleOptionFrame,
    QTableWidgetItem,
    QWidget,
    QWidgetItem,
)

from rem_card.ui.shared.components.oral_nutrition_widget import (  # noqa: E402
    DietAssignmentDialog,
    OralFactDialog,
    OralNutritionWidget,
)
from rem_card.ui.nurse_view.sectors.nurse_sector_2b import NurseSector2b  # noqa: E402
from rem_card.ui.rem_card_sectors.sector_2b import Sector2b  # noqa: E402
from rem_card.ui.shared.display_settings_storage import REMCARD_TABS  # noqa: E402
from rem_card.ui.shared.custom_message_box import CustomMessageBox  # noqa: E402
from rem_card.ui.shared.window_state import SavedFramelessDialogMixin  # noqa: E402
from rem_card.ui.procedures.procedures_panel import ProceduresPanel  # noqa: E402
from rem_card.ui.styles.component_styles import build_procedure_create_button_style  # noqa: E402
from rem_card.ui.styles.context_menu_style import _TextEditContextMenuFilter  # noqa: E402
from rem_card.ui.shared.unified_chrome import EntryChrome  # noqa: E402


def _application() -> QApplication:
    return QApplication.instance() or QApplication([])


def _template():
    return SimpleNamespace(
        id=1,
        name="Стол № 9",
        diet_text="Диета при сахарном диабете",
        is_default=True,
        schedule_json=[],
        details_json={},
    )


def _diet_version():
    return SimpleNamespace(
        id=17,
        admission_id=1,
        template_id=1,
        diet_name="Стол № 9",
        diet_text="Диета при сахарном диабете",
        effective_from=datetime(2026, 8, 30, 8, 0),
        schedule_json=[],
        details_json={},
        change_note="Первичное назначение",
        version=3,
    )


def test_oral_nutrition_tab_uses_remcard_cards_and_action_roles():
    _application()
    widget = OralNutritionWidget(role="doctor")

    assert widget.objectName() == "OralNutritionRoot"
    assert widget.outer_header.text() == "Пероральное питание"
    assert widget.outer_header.objectName() == "OralNutritionOuterHeader"
    assert widget.outer_body.objectName() == "OralNutritionOuterBody"
    for button in (widget.assign_btn, widget.edit_version_btn, widget.clear_btn, widget.undo_btn):
        assert button.objectName() == "OralSummaryButton"
    assert widget.add_planned_fact_btn.objectName() == "OralPrimaryButton"
    assert widget.edit_fact_btn.objectName() == "OralSecondaryButton"
    assert widget.delete_fact_btn.objectName() == "OralDangerButton"
    assert widget.intake_table.objectName() == "OralIntakeTable"
    assert len(widget.findChildren(QFrame, "OralNutritionSectionCard")) == 3
    assert 'QFrame#OralNutritionSummary[dietState="assigned"]' not in widget.styleSheet()
    assert "border-left: 4px solid" not in widget.styleSheet()
    assert "border-radius" in widget.styleSheet()
    assert widget.lower_layout.stretch(0) == 1
    assert widget.lower_layout.stretch(1) == 1


def test_diet_summary_buttons_reuse_procedure_create_style_without_icons():
    _application()
    widget = OralNutritionWidget(role="doctor")
    procedures = ProceduresPanel()
    procedure_style = build_procedure_create_button_style()
    diet_style = build_procedure_create_button_style("OralSummaryButton")

    assert procedure_style in procedures.findChild(QFrame, "procedures_frame").styleSheet()
    assert diet_style in widget.styleSheet()
    assert diet_style == procedure_style.replace("ProcedureCreateButton", "OralSummaryButton")
    procedures.add_cvc_btn.ensurePolished()
    for button in (widget.assign_btn, widget.edit_version_btn, widget.clear_btn, widget.undo_btn):
        button.ensurePolished()
        assert button.icon().isNull()
        assert button.minimumHeight() == procedures.add_cvc_btn.minimumHeight()
        assert button.minimumHeight() >= 36
        assert button.maximumHeight() == procedures.add_cvc_btn.maximumHeight()
        assert not button.styleSheet()


def test_diet_table_headers_match_ventilation_palette():
    _application()
    widget = OralNutritionWidget(role="doctor")
    page_style = widget.styleSheet().lower()
    dialog = DietAssignmentDialog([_template()])
    dialog_style = dialog.content_widget.styleSheet().lower()

    for style in (page_style, dialog_style):
        assert "background-color: #d9e2ec" in style
        assert "color: #243b53" in style
        assert "background-color: #cbd7e5" in style


def test_diet_buttons_match_procedure_dialog_visual_language():
    _application()
    widget = OralNutritionWidget(role="doctor")
    page_style = widget.styleSheet().lower()
    dialog = DietAssignmentDialog([_template()])
    dialog_style = dialog.content_widget.styleSheet().lower()

    for style in (page_style, dialog_style):
        assert "border-radius: 5px" in style
        assert "background-color: #2f80c0" in style
        assert "border: 1px solid #23689f" in style
        assert "background-color: #f4f7fb" in style
        assert "border: 1px solid #b9c5d3" in style
        assert "background-color: #9dbbd3" in style


def test_oral_nutrition_hides_redundant_plan_fact_footer_after_render():
    _application()
    widget = OralNutritionWidget(role="doctor")
    widget.admission_id = 1
    widget._snapshot = {"planned_rows": [], "events": [], "versions": [], "history": []}

    widget._render()

    assert widget.status_label.text().strip() == ""
    assert widget.status_label.isHidden()


@pytest.fixture
def oral_refresh_workers(monkeypatch):
    class FakeWorker(QObject):
        succeeded = Signal(object)
        failed = Signal(object)
        finished = Signal()
        instances = []

        def __init__(self, operation, parent=None):
            super().__init__(parent)
            self.operation = operation
            self.running = False
            self.__class__.instances.append(self)

        def start(self):
            self.running = True

        def isRunning(self):
            return self.running

        def complete(self, result):
            self.running = False
            self.succeeded.emit(result)
            self.finished.emit()

    monkeypatch.setattr(
        "rem_card.ui.shared.components.oral_nutrition_widget.AsyncCallThread",
        FakeWorker,
    )
    return FakeWorker.instances


def test_oral_nutrition_coalesces_overlapping_snapshot_refreshes(oral_refresh_workers):
    app = _application()
    service = SimpleNamespace(build_oral_nutrition_snapshot=lambda *_: {})
    widget = OralNutritionWidget(service=service, role="doctor")
    widget.admission_id = 1
    widget.shift_date = datetime(2026, 8, 30, 8, 0)

    widget.refresh_data()
    widget.refresh_data()

    assert len(oral_refresh_workers) == 1
    assert widget._refresh_pending is True

    oral_refresh_workers[0].complete({})
    app.processEvents()

    assert len(oral_refresh_workers) == 2
    assert widget._refresh_pending is False
    assert widget._refresh_worker is oral_refresh_workers[1]


@pytest.mark.parametrize("delivery", ["before_callback", "during_read", "after_read"])
def test_diet_save_reads_once_when_notification_is_covered(oral_refresh_workers, delivery):
    app = _application()
    callbacks = {}
    service = SimpleNamespace(
        enqueue_write=lambda _description, _operation, **kwargs: callbacks.update(kwargs),
        build_oral_nutrition_snapshot=lambda *_: {},
    )
    widget = OralNutritionWidget(service=service)
    widget.admission_id = 1
    widget.shift_date = datetime(2026, 8, 30, 8)
    widget._snapshot = {"change_id": 10}
    notification = {
        "forced": True, "force_sources": ["diet_version_assign"], "last_change_id": 11,
        "changed_entities": ["diet_plan_versions"],
    }

    widget._enqueue_write("diet_version_assign", lambda: None, show_diet_progress=True)
    if delivery == "before_callback":
        widget.handle_data_changes(notification)
        assert not oral_refresh_workers
    callbacks["on_success"]()
    app.processEvents()
    assert len(oral_refresh_workers) == 1
    if delivery == "during_read":
        widget.handle_data_changes(notification)

    oral_refresh_workers[0].complete({"change_id": 11})
    if delivery == "after_read":
        widget.handle_data_changes({**notification, "changed_entities": []})
    app.processEvents()

    assert len(oral_refresh_workers) == 1
    assert widget._snapshot["change_id"] == 11
    assert widget._diet_save_overlay.isHidden()


def test_external_diet_change_after_snapshot_cursor_triggers_followup(oral_refresh_workers):
    app = _application()
    widget = OralNutritionWidget(service=SimpleNamespace(build_oral_nutrition_snapshot=lambda *_: {}))
    widget.admission_id = 1
    widget.shift_date = datetime(2026, 8, 30, 8)
    widget._snapshot = {"change_id": 10}
    widget.refresh_data()
    widget.handle_data_changes({"last_change_id": 12, "changed_entities": ["oral_intake_events"]})

    oral_refresh_workers[0].complete({"change_id": 11})
    app.processEvents()

    assert len(oral_refresh_workers) == 2
    assert widget._snapshot["change_id"] == 10
    oral_refresh_workers[1].complete({"change_id": 12})
    assert widget._snapshot["change_id"] == 12


@pytest.mark.parametrize("notification", [
    {"forced": True, "force_sources": ["diet_version_assign"], "last_change_id": 4, "gap_detected": True},
    {"last_change_id": 10, "changed_entities": ["diet_templates"],
     "previous_settings_change_id": 4, "last_settings_change_id": 5},
])
def test_diet_refresh_keeps_gap_and_settings_notifications(oral_refresh_workers, notification):
    _application()
    widget = OralNutritionWidget(service=SimpleNamespace(build_oral_nutrition_snapshot=lambda *_: {}))
    widget.admission_id = 1
    widget.shift_date = datetime(2026, 8, 30, 8)
    widget._snapshot = {"change_id": 10}

    widget.handle_data_changes(notification)
    assert len(oral_refresh_workers) == 1


def test_intake_double_click_edits_existing_fact_instead_of_creating_one(monkeypatch):
    _application()
    widget = OralNutritionWidget(role="doctor")
    widget.intake_table.insertRow(0)
    item = QTableWidgetItem("Вода")
    event = SimpleNamespace(id=1)
    item.setData(Qt.UserRole, {"facts": [event]})
    item.setData(Qt.UserRole + 1, event)
    widget.intake_table.setItem(0, 0, item)
    edited = []
    created = []
    monkeypatch.setattr(widget, "_edit_selected_fact", lambda: edited.append(True))
    monkeypatch.setattr(widget, "_add_planned_fact", lambda: created.append(True))

    widget.intake_table.itemDoubleClicked.emit(item)

    assert widget.intake_table.currentRow() == 0
    assert edited == [True]
    assert created == []


def test_intake_double_click_creates_fact_when_selected_meal_has_no_fact(monkeypatch):
    _application()
    widget = OralNutritionWidget(role="doctor")
    widget.intake_table.insertRow(0)
    item = QTableWidgetItem("Завтрак")
    item.setData(Qt.UserRole, {"meal": "Завтрак", "facts": []})
    item.setData(Qt.UserRole + 1, None)
    widget.intake_table.setItem(0, 0, item)
    edited = []
    created = []
    monkeypatch.setattr(widget, "_edit_selected_fact", lambda: edited.append(True))
    monkeypatch.setattr(widget, "_add_planned_fact", lambda: created.append(True))

    widget.intake_table.itemDoubleClicked.emit(item)

    assert edited == []
    assert created == [True]


def test_nurse_double_click_edits_existing_intake_fact(monkeypatch):
    _application()
    widget = OralNutritionWidget(role="nurse")
    widget.intake_table.insertRow(0)
    event = SimpleNamespace(id=7, version=2, plan_version_id=3, planned_item_key="breakfast")
    planned = {"meal": "Завтрак", "facts": [event], "plan_version_id": 3, "key": "breakfast"}
    item = QTableWidgetItem("Завтрак")
    item.setData(Qt.UserRole, planned)
    item.setData(Qt.UserRole + 1, event)
    widget.intake_table.setItem(0, 0, item)
    opened = []
    monkeypatch.setattr(widget, "_open_fact_dialog", lambda plan, fact: opened.append((plan, fact)))

    widget.intake_table.itemDoubleClicked.emit(item)

    assert opened == [(planned, event)]


def test_nurse_double_click_adds_missing_intake_fact(monkeypatch):
    _application()
    widget = OralNutritionWidget(role="nurse")
    widget.intake_table.insertRow(0)
    planned = {"meal": "Обед", "facts": [], "plan_version_id": 3, "key": "lunch"}
    item = QTableWidgetItem("Обед")
    item.setData(Qt.UserRole, planned)
    item.setData(Qt.UserRole + 1, None)
    widget.intake_table.setItem(0, 0, item)
    opened = []
    monkeypatch.setattr(widget, "_open_fact_dialog", lambda plan, fact: opened.append((plan, fact)))

    widget.intake_table.itemDoubleClicked.emit(item)

    assert opened == [(planned, None)]


def test_nurse_fact_edit_is_saved_with_nurse_actor(monkeypatch):
    _application()
    saved = []
    planned_time = datetime(2026, 8, 30, 12, 0)
    planned = {"planned_dt": planned_time}
    event = SimpleNamespace(id=9, version=4)

    class AcceptedFactDialog:
        def __init__(self, **_kwargs):
            pass

        @staticmethod
        def exec():
            return True

        @staticmethod
        def data():
            return {
                "event_time": planned_time,
                "amount_ml": 180,
                "meal_name": "Обед",
                "note": "съедено полностью",
            }

    service = SimpleNamespace(
        update_oral_intake_fact=lambda event_id, **kwargs: saved.append((event_id, kwargs))
        or SimpleNamespace(version=5)
    )
    widget = OralNutritionWidget(service=service, role="nurse")
    monkeypatch.setattr(
        "rem_card.ui.shared.components.oral_nutrition_widget.OralFactDialog",
        AcceptedFactDialog,
    )
    monkeypatch.setattr(widget, "_restrictions_at", lambda _moment: {})
    monkeypatch.setattr(
        widget,
        "_enqueue_write",
        lambda _description, operation, after_success=None: operation(),
    )

    widget._open_fact_dialog(planned, event)

    assert saved[0][0] == 9
    assert saved[0][1]["actor"] == "nurse"
    assert saved[0][1]["expected_version"] == 4
    assert saved[0][1]["planned_time"] == planned_time


def test_fact_dialog_open_error_is_reported_without_escaping(monkeypatch):
    _application()
    warnings = []

    class BrokenFactDialog:
        def __init__(self, **_kwargs):
            raise RuntimeError("тестовая ошибка окна")

    widget = OralNutritionWidget(role="nurse")
    monkeypatch.setattr(
        "rem_card.ui.shared.components.oral_nutrition_widget.OralFactDialog",
        BrokenFactDialog,
    )
    monkeypatch.setattr(
        CustomMessageBox,
        "warning",
        lambda *args, **kwargs: warnings.append((args, kwargs)),
    )

    widget._open_fact_dialog({"meal": "Ужин"}, None)

    assert warnings
    assert "Не удалось открыть окно фактического потребления" in warnings[0][0][2]


def test_oral_write_result_is_applied_on_gui_thread():
    app = _application()
    callback_threads = []

    class BackgroundCallbackService:
        @staticmethod
        def enqueue_write(_description, operation, on_success=None, on_error=None):
            def run():
                try:
                    result = operation()
                except Exception as exc:
                    on_error(exc)
                else:
                    on_success(result)

            thread = threading.Thread(target=run)
            thread.start()
            thread.join()

    widget = OralNutritionWidget(service=BackgroundCallbackService(), role="nurse")
    gui_thread_id = threading.get_ident()

    widget._enqueue_write(
        "oral_fact_thread_test",
        lambda: SimpleNamespace(version=1),
        after_success=lambda _result: callback_threads.append(threading.get_ident()),
    )
    app.processEvents()

    assert callback_threads == [gui_thread_id]
    assert widget._write_pending is False


@pytest.mark.parametrize("outcome", ["saved", "write_error", "refresh_error", "context_changed"])
def test_diet_save_overlay_follows_write_and_refresh(monkeypatch, outcome):
    app = _application()
    callbacks = {}
    warnings = []

    def enqueue_write(description, operation, *, on_success, on_error):
        assert description == "diet_version_assign"
        callbacks.update(success=on_success, error=on_error)

    widget = OralNutritionWidget(service=SimpleNamespace(enqueue_write=enqueue_write))
    widget.admission_id = 1
    widget.shift_date = datetime(2026, 8, 30, 8, 0)
    widget._snapshot = {"active": _diet_version()}

    def start_refresh():
        widget._refresh_generation += 1

    monkeypatch.setattr(widget, "refresh_data", start_refresh)
    monkeypatch.setattr(DietAssignmentDialog, "exec", lambda self: QDialog.Accepted)
    monkeypatch.setattr(
        CustomMessageBox, "warning", lambda *_args: warnings.append(widget._diet_save_overlay.isVisible())
    )
    widget.resize(1100, 760)
    widget.show()
    widget._render()
    app.processEvents()

    overlay = widget._diet_save_overlay
    widget.assign_btn.click()
    assert overlay.isVisible()
    assert overlay.message_label.text() == "Сохраняем диету…"
    assert overlay.spinner_label._timer.isActive()
    assert not widget.assign_btn.isEnabled()

    if outcome == "write_error":
        callbacks["error"](RuntimeError("ошибка записи"))
        app.processEvents()
        assert warnings == [False]
        assert widget.assign_btn.isEnabled()
    elif outcome == "context_changed":
        widget.set_context(2, widget.shift_date)
        callbacks["success"]()
        app.processEvents()
        assert widget._refresh_generation == 1
    else:
        callbacks["success"]()
        app.processEvents()
        assert overlay.isVisible()
        assert overlay.message_label.text() == "Обновляем данные…"
        assert not widget.assign_btn.isEnabled()

        widget._apply_snapshot({}, generation=0)
        assert overlay.isVisible()
        if outcome == "refresh_error":
            widget._refresh_failed(RuntimeError("ошибка чтения"), generation=1)
            assert widget.status_label.text() == "Диета сохранена. Не удалось обновить данные: ошибка чтения"
        else:
            snapshot = {"active": _diet_version()}
            widget._apply_snapshot(snapshot, generation=1)
            assert widget._snapshot is snapshot
        assert widget.assign_btn.isEnabled()

    assert not overlay.isVisible()
    assert not overlay.spinner_label._timer.isActive()


def test_oral_nutrition_navigation_is_named_diet_for_both_roles():
    _application()
    doctor_tabs = Sector2b()
    nurse_tabs = NurseSector2b()

    assert doctor_tabs.btn_oral_nutrition.text() == "Диета"
    assert nurse_tabs.btn_oral_nutrition.text() == "Диета"
    assert next(item for item in REMCARD_TABS["doctor"] if item["id"] == "oral_nutrition")["label"] == "Диета"
    assert next(item for item in REMCARD_TABS["nurse"] if item["id"] == "oral_nutrition")["label"] == "Диета"


def test_diet_assignment_dialog_styles_inner_surface_and_custom_controls():
    _application()
    dialog = DietAssignmentDialog([_template()])

    style = dialog.content_widget.styleSheet()
    buttons = dialog.findChild(QDialogButtonBox)

    assert dialog.content_widget.objectName() == "OralNutritionDialogBody"
    assert dialog.title_bar.title_label.text() == "Назначение диеты"
    assert any(
        label.text() == "Основные параметры диеты"
        for label in dialog.findChildren(QLabel, "OralDialogSectionTitle")
    )
    assert len(dialog.findChildren(QFrame, "OralDialogSection")) == 3
    assert "combo_arrow_down.svg" in style
    assert "spin_arrow_up.svg" in style
    assert buttons.button(QDialogButtonBox.Save).objectName() == "OralDialogPrimaryButton"
    assert buttons.button(QDialogButtonBox.Cancel).objectName() == "OralDialogSecondaryButton"
    assert buttons.button(QDialogButtonBox.Save).text() == "Сохранить"
    assert buttons.button(QDialogButtonBox.Cancel).text() == "Отмена"
    assert dialog.remove_row_btn.objectName() == "OralDialogDangerButton"


def test_diet_assignment_dialog_is_resizable_and_restores_saved_geometry(tmp_path, monkeypatch):
    _application()
    settings = QSettings(str(tmp_path / "diet-assignment-dialog.ini"), QSettings.IniFormat)
    monkeypatch.setattr(DietAssignmentDialog, "_settings", lambda self: settings)

    first_dialog = DietAssignmentDialog([_template()])
    # Offscreen Qt exposes an 800 px-wide virtual screen, while the dialog's
    # required minimum width is 820 px. Keep the saved geometry within the
    # platform's normalized bounds so the persistence assertion is portable.
    first_dialog.setGeometry(1, 40, 820, 740)
    first_dialog._save_saved_geometry()

    restored_dialog = DietAssignmentDialog([_template()])

    assert isinstance(restored_dialog, SavedFramelessDialogMixin)
    assert restored_dialog.isSizeGripEnabled() is True
    assert restored_dialog.geometry().x() == 1
    assert restored_dialog.geometry().y() == 40
    assert restored_dialog.geometry().width() == 820
    assert restored_dialog.geometry().height() == 740


@pytest.mark.parametrize("font_size", [13, 18])
def test_diet_schedule_editors_fit_all_columns_without_shrinking_font(tmp_path, monkeypatch, font_size):
    app = _application()
    settings = QSettings(str(tmp_path / "diet-editor-layout.ini"), QSettings.IniFormat)
    monkeypatch.setattr(DietAssignmentDialog, "_settings", lambda self: settings)
    dialog = DietAssignmentDialog([])
    table = dialog.schedule_table
    font = QFont("Segoe UI")
    font.setPixelSize(font_size)
    table.setFont(font)
    dialog._add_schedule_row("Первый завтрак", "08:00", 250, "После процедуры")
    dialog.show()
    app.processEvents()
    assert table.rowHeight(0) == 32
    assert dialog.minimumHeight() == 680

    values = ("Обед", "12:30", "1250", "Дробно")
    for column, value in enumerate(values):
        item = table.item(0, column)
        table.setCurrentItem(item)
        table.editItem(item)
        app.processEvents()
        editor = app.focusWidget()
        assert isinstance(editor, QLineEdit)
        assert table.visualItemRect(item).contains(editor.geometry())
        assert editor.height() >= editor.sizeHint().height()
        assert editor.font().pixelSize() == font_size

        option = QStyleOptionFrame()
        editor.initStyleOption(option)
        content_rect = editor.style().subElementRect(QStyle.SE_LineEditContents, option, editor)
        assert content_rect.height() >= editor.fontMetrics().height() + 2
        assert content_rect.width() >= editor.fontMetrics().horizontalAdvance(editor.text()) + 4

        editor.setText(value)
        QTest.keyClick(editor, Qt.Key_Return)
        app.processEvents()
        assert item.text() == value

    schedule = dialog.data()["schedule_json"]
    assert schedule[0]["meal"] == "Обед"
    assert schedule[0]["time"] == "12:30"
    assert schedule[0]["amount"] == 1250
    assert schedule[0]["note"] == "Дробно"


def test_existing_diet_assignment_dialog_offers_confirmed_delete(monkeypatch):
    _application()
    dialog = DietAssignmentDialog([_template()], version=_diet_version())
    confirmations = []
    monkeypatch.setattr(
        CustomMessageBox,
        "question",
        lambda *args, **kwargs: confirmations.append((args, kwargs)) or CustomMessageBox.Yes,
    )

    assert dialog.delete_button.text() == "Удалить"
    assert dialog.delete_button.objectName() == "OralDialogDangerButton"
    assert dialog.delete_button.isHidden() is False

    dialog.delete_button.click()

    assert confirmations
    assert dialog.delete_requested is True
    assert dialog.result() == QDialog.Accepted


def test_edit_selected_diet_deactivates_after_click_outside_changes_table():
    app = _application()
    widget = OralNutritionWidget(role="doctor")
    widget.admission_id = 1
    widget._snapshot = {
        "active": _diet_version(),
        "versions": [_diet_version()],
        "planned_rows": [],
        "events": [],
        "history": [],
    }
    widget.resize(1100, 760)
    widget.show()
    widget._render()
    app.processEvents()

    text_role = QPalette.ColorRole.ButtonText
    assert widget.assign_btn.isEnabled() is True
    active_color = widget.assign_btn.palette().color(text_role)
    assert widget.edit_version_btn.isEnabled() is False
    disabled_color = widget.edit_version_btn.palette().color(text_role)
    assert disabled_color != active_color

    widget.version_table.selectRow(0)
    app.processEvents()
    assert widget.edit_version_btn.isEnabled() is True
    assert widget.edit_version_btn.palette().color(text_role) == active_color
    assert widget._selected_version() is not None

    QTest.mouseClick(widget.intake_table.viewport(), Qt.LeftButton, pos=QPoint(12, 12))
    app.processEvents()

    assert widget.version_table.selectionModel().hasSelection() is False
    assert widget._selected_version() is None
    assert widget.edit_version_btn.isEnabled() is False
    assert widget.edit_version_btn.palette().color(text_role) == disabled_color


def test_diet_change_comment_shows_full_text_in_tooltip():
    _application()
    version = _diet_version()
    version.change_note = "Длинный комментарий к изменению назначения после обследования"
    widget = OralNutritionWidget(role="doctor")
    widget.admission_id = 1
    widget._snapshot = {
        "active": version,
        "versions": [version],
        "planned_rows": [],
        "events": [],
        "history": [],
    }

    widget._render()

    assert widget.version_table.item(0, 2).toolTip() == version.change_note


def test_edit_selected_diet_button_keeps_selection_until_action_runs(monkeypatch):
    app = _application()
    selected = _diet_version()
    widget = OralNutritionWidget(role="doctor")
    widget.admission_id = 1
    widget.shift_date = datetime(2026, 8, 30, 8, 0)
    widget._snapshot = {
        "active": selected,
        "versions": [selected],
        "planned_rows": [],
        "events": [],
        "history": [],
    }
    opened = []
    monkeypatch.setattr(widget, "_open_assignment", lambda version: opened.append(version))
    widget.resize(1100, 760)
    widget.show()
    widget._render()
    app.processEvents()

    widget.version_table.selectRow(0)
    app.processEvents()
    QTest.mouseClick(widget.edit_version_btn, Qt.LeftButton)
    app.processEvents()

    assert opened == [selected]


def test_system_window_press_over_edit_button_does_not_clear_diet_selection():
    app = _application()
    widget = OralNutritionWidget(role="doctor")
    widget.admission_id = 1
    widget._snapshot = {
        "active": _diet_version(),
        "versions": [_diet_version()],
        "planned_rows": [],
        "events": [],
        "history": [],
    }
    widget.resize(1100, 760)
    widget.show()
    widget._render()
    app.processEvents()
    widget.version_table.selectRow(0)
    app.processEvents()

    global_position = widget.edit_version_btn.mapToGlobal(widget.edit_version_btn.rect().center())
    event = QMouseEvent(
        QEvent.MouseButtonPress,
        QPointF(0, 0),
        QPointF(global_position),
        Qt.LeftButton,
        Qt.LeftButton,
        Qt.NoModifier,
    )

    widget.eventFilter(widget.windowHandle(), event)

    assert widget.version_table.selectionModel().hasSelection() is True
    assert widget.edit_version_btn.isEnabled() is True


def test_version_selection_filter_accepts_system_window_mouse_events():
    _application()
    widget = OralNutritionWidget(role="doctor")
    system_window = QWindow()

    assert widget.eventFilter(system_window, QEvent(QEvent.MouseButtonPress)) is False


def test_global_event_filters_ignore_qwidget_items():
    app = _application()
    watched_widget = QWidget()
    widget_item = QWidgetItem(watched_widget)
    event = QEvent(QEvent.Resize)
    nutrition_widget = OralNutritionWidget(role="doctor")
    context_menu_filter = _TextEditContextMenuFilter(app)
    owner = QWidget()
    chrome = EntryChrome(owner, QWidget())

    assert nutrition_widget.eventFilter(widget_item, event) is False
    assert context_menu_filter.eventFilter(widget_item, event) is False
    assert chrome.eventFilter(widget_item, event) is False

    owner.deleteLater()
    app.sendPostedEvents(None, QEvent.DeferredDelete)
    app.processEvents()


def test_edit_dialog_delete_request_removes_selected_diet_version(monkeypatch):
    _application()
    selected = _diet_version()
    deleted = []

    class DeleteDialog:
        delete_requested = True

        def __init__(self, _templates, version=None, parent=None):
            assert version is selected
            assert parent is widget

        @staticmethod
        def exec():
            return True

    service = SimpleNamespace(
        delete_diet_version=lambda admission_id, version_id, expected_version=None: deleted.append(
            (admission_id, version_id, expected_version)
        )
    )
    widget = OralNutritionWidget(service=service, role="doctor")
    widget.admission_id = 1
    widget._snapshot = {"templates": []}
    monkeypatch.setattr(
        "rem_card.ui.shared.components.oral_nutrition_widget.DietAssignmentDialog",
        DeleteDialog,
    )
    monkeypatch.setattr(
        widget,
        "_enqueue_write",
        lambda description, operation, after_success=None: operation(),
    )

    widget._open_assignment(selected)

    assert deleted == [(1, 17, 3)]


def test_diet_assignment_restrictions_cannot_be_selected_together():
    _application()
    dialog = DietAssignmentDialog([_template()])

    dialog.on_demand_check.setChecked(True)
    dialog.no_fluids_check.setChecked(True)
    assert dialog.no_fluids_check.isChecked() is True
    assert dialog.on_demand_check.isChecked() is False

    dialog.on_demand_check.setChecked(True)
    assert dialog.on_demand_check.isChecked() is True
    assert dialog.no_fluids_check.isChecked() is False


def test_no_fluids_disables_and_clears_daily_fluid_amount():
    _application()
    dialog = DietAssignmentDialog([_template()])
    dialog.daily_fluid_spin.setValue(600)

    dialog.no_fluids_check.setChecked(True)

    assert dialog.daily_fluid_spin.isEnabled() is False
    assert dialog.daily_fluid_spin.value() == 0
    assert dialog.data()["details_json"]["daily_fluid_ml"] is None

    dialog.no_fluids_check.setChecked(False)
    assert dialog.daily_fluid_spin.isEnabled() is True


def test_new_assignment_starts_with_blank_individual_diet_and_resets_template_values():
    _application()
    template = _template()
    template.schedule_json = json.dumps([
        {"key": "breakfast", "meal": "Завтрак", "time": "08:00", "amount": 250, "note": ""}
    ])
    template.details_json = {
        "consistency": "Протёртая",
        "temperature": "Тёплая",
        "salt_limit": "до 5 г/сут",
        "daily_fluid_ml": 600,
        "fractional": True,
        "special_instructions": "Кормить медленно",
    }
    dialog = DietAssignmentDialog([template])

    assert dialog.template_combo.currentData() is None
    assert dialog.name_input.text() == ""
    assert dialog.schedule_table.rowCount() == 0

    dialog.template_combo.setCurrentIndex(dialog.template_combo.findData(template.id))
    dialog.change_note_input.setPlainText("Комментарий прошлого назначения")
    dialog.clear_mode_combo.setCurrentIndex(2)
    assert dialog.name_input.text() == template.name
    assert dialog.daily_fluid_spin.value() == 600
    assert dialog.schedule_table.rowCount() == 1

    dialog.template_combo.setCurrentIndex(0)

    assert dialog.template_combo.currentData() is None
    assert dialog.name_input.text() == ""
    assert dialog.text_input.text() == ""
    assert dialog.consistency_combo.currentText() == ""
    assert dialog.temperature_combo.currentText() == ""
    assert dialog.salt_input.text() == ""
    assert dialog.daily_fluid_spin.value() == 0
    assert dialog.fractional_check.isChecked() is False
    assert dialog.instructions_input.toPlainText() == ""
    assert dialog.change_note_input.toPlainText() == ""
    assert dialog.clear_mode_combo.currentData() == "preserve"
    assert dialog.schedule_table.rowCount() == 0


def test_existing_patient_assignment_uses_active_diet_as_clean_starting_copy(monkeypatch):
    from rem_card.services.concurrency import EXPECTED_ABSENT

    app = _application()
    active = _diet_version()
    widget = OralNutritionWidget(role="doctor")
    widget.admission_id = 1
    widget.shift_date = datetime(2026, 8, 30, 8, 0)
    widget._snapshot = {
        "active": active,
        "versions": [active],
        "planned_rows": [],
        "events": [],
        "history": [],
    }
    opened = []
    monkeypatch.setattr(
        widget,
        "_open_assignment",
        lambda version, initial_version=None: opened.append((version, initial_version)),
    )
    widget._render()

    QTest.mouseClick(widget.assign_btn, Qt.LeftButton)
    app.processEvents()

    assert opened == [(None, active)]

    dialog = DietAssignmentDialog([_template()], initial_version=active)
    assert dialog.template_combo.currentData() == active.template_id
    assert dialog.name_input.text() == active.diet_name
    assert dialog.change_note_input.toPlainText() == ""
    assert dialog.delete_button.isHidden() is True
    assert dialog.data()["version_id"] is None
    assert dialog.data()["expected_version"] == EXPECTED_ABSENT

    editor = DietAssignmentDialog([_template()], version=active)
    assert editor.data()["version_id"] == active.id
    assert editor.data()["expected_version"] == active.version


def test_patient_context_switch_clears_stale_diet_before_refresh(monkeypatch):
    _application()
    widget = OralNutritionWidget(service=object(), role="doctor")
    widget.admission_id = 1
    widget.shift_date = datetime(2026, 8, 30, 8, 0)
    widget._snapshot = {"active": _diet_version(), "templates": [_template()]}
    monkeypatch.setattr(widget, "refresh_data", lambda: None)

    widget.set_context(2, datetime(2026, 8, 30, 8, 0))

    assert widget._snapshot == {}
    assert widget._context_loading is True
    assert widget.assign_btn.isEnabled() is False


def test_hunger_disables_diet_parameters_and_meal_schedule_only():
    _application()
    dialog = DietAssignmentDialog([_template()])
    dialog.fractional_check.setChecked(True)
    schedule_rows = dialog.schedule_table.rowCount()

    dialog.no_food_check.setChecked(True)

    assert dialog.diet_parameters_widget.isEnabled() is False
    assert dialog.schedule_frame.isEnabled() is False
    assert dialog.fractional_check.isEnabled() is False
    assert dialog.fractional_check.isChecked() is False
    assert dialog.no_food_check.isEnabled() is True
    assert dialog.on_demand_check.isEnabled() is True
    assert dialog.no_fluids_check.isEnabled() is True

    dialog.on_demand_check.setChecked(True)
    dialog.no_fluids_check.setChecked(True)
    assert dialog.on_demand_check.isChecked() is False
    assert dialog.no_fluids_check.isChecked() is True

    data = dialog.data()
    assert data["template_id"] is None
    assert data["diet_name"] == "Голод"
    assert data["diet_text"] == "Пациент голодает"
    assert data["schedule_json"] == []
    assert data["details_json"]["fractional"] is False
    assert data["details_json"]["no_food"] is True
    assert data["details_json"]["no_fluids"] is True
    assert data["details_json"]["on_demand"] is False

    dialog.no_food_check.setChecked(False)
    assert dialog.diet_parameters_widget.isEnabled() is True
    assert dialog.schedule_frame.isEnabled() is True
    assert dialog.fractional_check.isEnabled() is True
    assert dialog.schedule_table.rowCount() == schedule_rows


def test_hunger_with_no_fluids_disables_unplanned_intake_for_both_roles(monkeypatch):
    _application()
    opened = []

    class UnexpectedFactDialog:
        def __init__(self, **_kwargs):
            opened.append(True)

    monkeypatch.setattr(
        "rem_card.ui.shared.components.oral_nutrition_widget.OralFactDialog",
        UnexpectedFactDialog,
    )
    for role in ("doctor", "nurse"):
        active = _diet_version()
        active.details_json = {"no_food": True, "no_fluids": True}
        widget = OralNutritionWidget(role=role)
        widget.admission_id = 1
        widget.shift_date = datetime(2026, 8, 30, 8, 0)
        widget._snapshot = {
            "active": active,
            "versions": [active],
            "planned_rows": [],
            "events": [],
            "history": [],
        }

        widget._render()

        assert widget.add_unplanned_btn.isEnabled() is False
        assert "голод" in widget.add_unplanned_btn.toolTip().lower()
        assert "жидкости" in widget.add_unplanned_btn.toolTip().lower()
        widget._open_fact_dialog(None, None)

    assert opened == []


def test_single_diet_restriction_does_not_disable_unplanned_intake():
    _application()
    for details in ({"no_food": True}, {"no_fluids": True}):
        active = _diet_version()
        active.details_json = details
        widget = OralNutritionWidget(role="nurse")
        widget.admission_id = 1
        widget.shift_date = datetime(2026, 8, 30, 8, 0)
        widget._snapshot = {
            "active": active,
            "versions": [active],
            "planned_rows": [],
            "events": [],
            "history": [],
        }

        widget._render()

        assert widget.add_unplanned_btn.isEnabled() is True
        assert widget.add_unplanned_btn.toolTip() == ""


def test_oral_fact_dialog_uses_same_dialog_design_language():
    _application()
    planned_time = datetime(2026, 8, 30, 12, 0)
    dialog = OralFactDialog(
        planned_item={"meal": "Завтрак", "amount": 250, "planned_dt": planned_time},
        shift_date=datetime(2026, 8, 30, 8, 0),
    )
    buttons = dialog.findChild(QDialogButtonBox)

    assert dialog.content_widget.objectName() == "OralNutritionDialogBody"
    assert len(dialog.findChildren(QFrame, "OralDialogSection")) == 1
    assert "combo_arrow_down.svg" in dialog.content_widget.styleSheet()
    assert buttons.button(QDialogButtonBox.Save).objectName() == "OralDialogPrimaryButton"
    assert buttons.button(QDialogButtonBox.Cancel).objectName() == "OralDialogSecondaryButton"
    assert buttons.button(QDialogButtonBox.Save).text() == "Сохранить"
    assert buttons.button(QDialogButtonBox.Cancel).text() == "Отмена"
    assert dialog.allowed_start == datetime(2026, 8, 30, 9, 0)
    assert dialog.allowed_end == datetime(2026, 8, 31, 7, 59)
    assert dialog.time_edit.minimumDateTime().toPython() == dialog.allowed_start
    assert dialog.time_edit.maximumDateTime().toPython() == dialog.allowed_end
    assert not hasattr(dialog, "time_window_label")
    assert dialog.time_edit.calendarWidget() in dialog._oral_popup_widgets


def test_oral_fact_dialog_accepts_and_preserves_explicit_zero_amount():
    _application()
    moment = datetime(2026, 8, 30, 12, 0)
    event = SimpleNamespace(
        event_time=moment,
        amount_ml=0,
        meal_name="Обед",
        note="Отказался от пищи",
    )
    dialog = OralFactDialog(
        planned_item={"meal": "Обед", "amount": 100, "planned_dt": moment},
        event=event,
        shift_date=datetime(2026, 8, 30, 8, 0),
    )

    assert dialog.amount_spin.minimum() == 0
    assert dialog.amount_spin.value() == 0
    assert dialog.data()["amount_ml"] == 0


class _VersionedFactService:
    def __init__(self, fact):
        self.current = fact
        self.undo_last_calls = 0

    @staticmethod
    def _copy(fact, **changes):
        data = dict(vars(fact))
        data.update(changes)
        return SimpleNamespace(**data)

    def update_oral_intake_fact(
        self,
        event_id,
        event_time,
        amount_ml,
        *,
        expected_version=None,
        meal_name="",
        note="",
        **_kwargs,
    ):
        if (
            self.current is None
            or int(event_id) != int(self.current.id)
            or int(expected_version or 0) != int(self.current.version)
        ):
            raise RuntimeError("Факт питания был изменен другим пользователем")
        self.current = self._copy(
            self.current,
            event_time=event_time,
            amount_ml=float(amount_ml),
            meal_name=meal_name,
            note=note,
            version=int(self.current.version) + 1,
        )
        return self.current

    def delete_oral_intake_fact(self, event_id, expected_version=None):
        if (
            self.current is None
            or int(event_id) != int(self.current.id)
            or int(expected_version or 0) != int(self.current.version)
        ):
            raise RuntimeError("Факт питания был изменен другим пользователем")
        self.current = None

    def create_oral_intake_fact(self, admission_id, event_time, amount_ml, **kwargs):
        self.current = SimpleNamespace(
            id=91,
            admission_id=admission_id,
            shift_start=datetime(2026, 8, 30, 8, 0),
            event_time=event_time,
            amount_ml=float(amount_ml),
            plan_version_id=kwargs.get("plan_version_id"),
            planned_item_key=kwargs.get("planned_item_key"),
            entry_kind=kwargs.get("entry_kind", "unplanned"),
            meal_name=kwargs.get("meal_name", ""),
            note=kwargs.get("note", ""),
            version=1,
        )
        return self.current

    def undo_last_oral_intake_action(self, *_args):
        self.undo_last_calls += 1
        raise AssertionError("Глобальная отмена по роли не должна вызываться")


def _fact_state_fixture(amount, version):
    return SimpleNamespace(
        id=17,
        admission_id=1,
        shift_start=datetime(2026, 8, 30, 8, 0),
        event_time=datetime(2026, 8, 30, 12, 0),
        amount_ml=float(amount),
        plan_version_id=3,
        planned_item_key="lunch",
        entry_kind="planned",
        meal_name="Обед",
        note="",
        version=version,
    )


def _remember_update(widget, before, after):
    widget._remember_undo(
        {
            "kind": "restore",
            "before": widget._fact_state(before),
            "after": widget._fact_state(after),
            "event_id": after.id,
            "expected_version": after.version,
            "planned_time": after.event_time,
        }
    )


def test_repeated_undo_rebases_consecutive_changes_from_current_session(monkeypatch):
    app = _application()
    original = _fact_state_fixture(100, 1)
    service = _VersionedFactService(original)
    widget = OralNutritionWidget(service=service, role="nurse")
    widget.admission_id = 1
    widget.shift_date = datetime(2026, 8, 30, 8, 0)
    monkeypatch.setattr(widget, "refresh_data", lambda: None)

    first = service.update_oral_intake_fact(
        17, original.event_time, 200, expected_version=1, meal_name="Обед"
    )
    _remember_update(widget, original, first)
    second = service.update_oral_intake_fact(
        17, first.event_time, 300, expected_version=2, meal_name="Обед"
    )
    _remember_update(widget, first, second)

    widget._undo_last()
    app.processEvents()
    assert service.current.amount_ml == 200
    assert service.current.version == 4
    assert widget._local_undo[-1]["expected_version"] == 4

    widget._undo_last()
    app.processEvents()
    assert service.current.amount_ml == 100
    assert service.current.version == 5
    assert widget._local_undo == []


def test_undo_stops_before_intervening_change_to_same_fact(monkeypatch):
    app = _application()
    warnings = []
    original = _fact_state_fixture(100, 1)
    service = _VersionedFactService(original)
    widget = OralNutritionWidget(service=service, role="nurse")
    widget.admission_id = 1
    widget.shift_date = datetime(2026, 8, 30, 8, 0)
    monkeypatch.setattr(widget, "refresh_data", lambda: None)
    monkeypatch.setattr(
        CustomMessageBox,
        "warning",
        lambda *args, **kwargs: warnings.append((args, kwargs)),
    )

    own_first = service.update_oral_intake_fact(
        17, original.event_time, 200, expected_version=1, meal_name="Обед"
    )
    _remember_update(widget, original, own_first)
    foreign = service.update_oral_intake_fact(
        17, own_first.event_time, 250, expected_version=2, meal_name="Обед"
    )
    own_second = service.update_oral_intake_fact(
        17, foreign.event_time, 300, expected_version=3, meal_name="Обед"
    )
    _remember_update(widget, foreign, own_second)

    widget._undo_last()
    app.processEvents()
    assert service.current.amount_ml == 250
    assert len(widget._local_undo) == 1
    assert widget._local_undo[-1]["expected_version"] == 2

    widget._undo_last()
    app.processEvents()
    assert service.current.amount_ml == 250
    assert len(widget._local_undo) == 1
    assert warnings
    assert "изменен другим пользователем" in warnings[-1][0][2]


def test_undo_stops_when_peer_returns_fact_to_the_same_value(monkeypatch):
    app = _application()
    original = _fact_state_fixture(100, 1)
    service = _VersionedFactService(original)
    widget = OralNutritionWidget(service=service, role="nurse")
    widget.admission_id = 1
    widget.shift_date = original.shift_start
    monkeypatch.setattr(widget, "refresh_data", lambda: None)
    warnings = []
    monkeypatch.setattr(CustomMessageBox, "warning", lambda *args: warnings.append(args))

    def update(before, amount):
        return service.update_oral_intake_fact(
            before.id, before.event_time, amount, expected_version=before.version, meal_name="Обед",
        )

    own_first = update(original, 200)
    _remember_update(widget, original, own_first)
    foreign = update(update(own_first, 250), 200)
    own_second = update(foreign, 300)
    _remember_update(widget, foreign, own_second)

    widget._undo_last()
    app.processEvents()
    assert service.current.amount_ml == 200 and service.current.version == 6
    assert widget._local_undo[-1]["expected_version"] == 2
    widget._undo_last()
    app.processEvents()
    assert service.current.amount_ml == 200 and service.current.version == 6
    assert warnings


def test_accepted_refresh_notifies_balance_without_waiting_for_a_local_write(monkeypatch):
    _application()
    widget = OralNutritionWidget(role="doctor")
    monkeypatch.setattr(widget, "_render", lambda: None)
    snapshots = []
    widget.data_changed.connect(lambda: snapshots.append(widget._snapshot))
    for version, amount in [(12, 80), (13, 130), (12, 80)]:
        widget._apply_snapshot(
            {"change_id": version, "events": [_fact_state_fixture(amount, version)], "planned_rows": []},
            generation=widget._refresh_generation,
        )
    assert [item["events"][0].amount_ml for item in snapshots] == [80, 130]
    assert widget._snapshot["change_id"] == 13


def test_late_diet_failure_names_original_card_and_preserves_pending_write_after_reopen(monkeypatch):
    app = _application()
    requests, notices = [], []
    service = SimpleNamespace(enqueue_write=lambda _description, _operation, **kwargs: requests.append(kwargs))
    widget = OralNutritionWidget(service=service, role="nurse")
    monkeypatch.setattr(widget, "refresh_data", lambda: None)
    monkeypatch.setattr(
        "rem_card.ui.shared.components.oral_nutrition_widget.show_detached_clinical_write_failure",
        lambda _parent, error, **kwargs: notices.append((error, kwargs)),
    )
    shift_date = datetime(2026, 8, 30, 8)
    widget.set_context(1, shift_date)
    widget._enqueue_write("original", lambda: None)
    widget.set_context(2, shift_date)
    widget.set_context(1, shift_date)
    widget._enqueue_write("new_visit", lambda: None)
    error = RuntimeError("original attempt failed")
    requests[0]["on_error"](error)
    app.processEvents()
    assert len(notices) == 1
    assert notices[0][0] is error and notices[0][1]["admission_id"] == 1
    assert widget._write_pending
    requests[1]["on_success"](None)
    app.processEvents()
    assert not widget._write_pending


def test_diet_refreshes_deferred_peer_change_after_a_failed_local_write(monkeypatch):
    app = _application()
    requests, refreshes = [], []
    service = SimpleNamespace(enqueue_write=lambda _description, _operation, **kwargs: requests.append(kwargs))
    widget = OralNutritionWidget(service=service, role="nurse")
    widget.admission_id = 1
    widget.shift_date = datetime(2026, 8, 30, 8)
    monkeypatch.setattr(widget, "refresh_data", lambda: refreshes.append(True))
    monkeypatch.setattr(CustomMessageBox, "warning", lambda *_: None)
    widget._enqueue_write("original", lambda: None)
    widget.handle_data_changes({"changed_entities": ["oral_intake_events"], "last_change_id": 12})
    assert not refreshes and widget._refresh_change_id == 12

    requests[0]["on_error"](RuntimeError("test save failure"))
    app.processEvents()

    assert refreshes == [True] and not widget._write_pending


def test_empty_nurse_undo_does_not_fall_back_to_role_wide_database_action():
    _application()
    service = _VersionedFactService(_fact_state_fixture(100, 1))
    widget = OralNutritionWidget(service=service, role="nurse")
    widget.admission_id = 1

    widget._undo_last()

    assert service.undo_last_calls == 0
    assert widget.status_label.text() == "Нет действия текущего сеанса для отмены"


def test_oral_popup_wrappers_are_retained_for_dialog_lifetime():
    _application()
    dialog = DietAssignmentDialog([_template()])

    retained = dialog._oral_popup_widgets

    assert retained
    assert dialog.effective_edit.calendarWidget() in retained
    assert dialog.template_combo.view() in retained


def test_oral_modal_dialog_is_deleted_on_gui_event_loop():
    app = _application()
    widget = OralNutritionWidget(role="doctor")
    dialog = widget._own_modal_dialog(QDialog(widget))
    dialog_key = id(dialog)

    widget._dispose_modal_dialog(dialog)
    app.sendPostedEvents(None, QEvent.DeferredDelete)
    app.processEvents()

    assert dialog_key not in widget._owned_modal_dialogs


def test_oral_dialog_lifecycle_survives_background_gc_stress():
    app = _application()
    widget = OralNutritionWidget(role="doctor")
    planned_time = datetime(2026, 8, 30, 12, 0)

    for index in range(20):
        if index % 2:
            dialog = DietAssignmentDialog([_template()], parent=widget)
        else:
            dialog = OralFactDialog(
                planned_item={"meal": "Обед", "amount": 250, "planned_dt": planned_time},
                shift_date=datetime(2026, 8, 30, 8, 0),
                parent=widget,
            )
        widget._own_modal_dialog(dialog)
        QTimer.singleShot(0, dialog.reject)
        assert dialog.exec() == QDialog.Rejected

        collector = threading.Thread(target=gc.collect)
        collector.start()
        collector.join()

        widget._dispose_modal_dialog(dialog)
        app.sendPostedEvents(None, QEvent.DeferredDelete)
        app.processEvents()

        collector = threading.Thread(target=gc.collect)
        collector.start()
        collector.join()

    assert widget._owned_modal_dialogs == {}


def test_oral_fact_early_window_does_not_cross_medical_day_start():
    _application()
    dialog = OralFactDialog(
        planned_item={"meal": "Завтрак", "amount": 250, "planned_dt": datetime(2026, 8, 30, 9, 0)},
        shift_date=datetime(2026, 8, 30, 8, 0),
    )

    assert dialog.allowed_start == datetime(2026, 8, 30, 8, 0)
    assert dialog.allowed_end == datetime(2026, 8, 31, 7, 59)
