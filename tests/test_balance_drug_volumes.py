from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from rem_card.data.dto.remcard_dto import AdministrationDTO, OrderDTO
from rem_card.services.balance_calculator import BalanceCalculator, engine
from rem_card.services.report_balance import build_print_balance_final
from rem_card.ui.doctor_view.components.order_input_handler import OrderInputHandler


@pytest.fixture
def catalog(monkeypatch):
    drugs = {
        "drug": dict(group="test", form_key="solution_iv", form_unit="ml", forms=[2],
                     unit="mg", default_dose=2, concentration_mg_ml=0.5, admin_type="spray",
                     latin="TestDrug"),
    }
    monkeypatch.setattr(engine, "drugs", drugs)
    monkeypatch.setattr(engine, "forms", {
        "solution_iv": {"name_ru": "Раствор", "latin_abbr": "S."},
        "tablet": {"name_ru": "Таблетки", "latin_abbr": "T."},
    })
    monkeypatch.setattr(engine, "admin_types", {"spray": {"name_ru": "Ингаляционно"}})
    monkeypatch.setattr(engine, "managed_catalog_revision", lambda: None)
    monkeypatch.setattr(engine, "ensure_catalog_ready", lambda **kwargs: True)
    monkeypatch.setattr(engine, "reload_if_changed", lambda **kwargs: False)
    monkeypatch.setattr(BalanceCalculator, "refresh_engine_if_due_in_background", lambda: False)
    return drugs


@pytest.mark.parametrize("dose,unit", [
    (500, "мкг"), (500, "mcg"), (500, "µg"), (500, "ug"), (0.5, "мг"),
    (0.5, "MG"), (0.0005, "г"), (0.0005, "g"), (1, "мл"), (0.001, "l"),
])
def test_actual_dose_takes_precedence_over_catalog_defaults(catalog, dose, unit):
    order = OrderDTO(drug_key="drug", dose_value=dose, dose_unit=unit,
                     comment="NaCl 10 мл [ROUTE:В/в струйно]")
    assert BalanceCalculator.get_order_volumes(order) == (10, 1, "infusion")


@pytest.mark.parametrize("key,unit,dose,concentration,form,form_unit,expected", [
    ("Tranexam", "mg", 1000, 50, 5, "ml", 20),
    ("GOMK", "mg", 6000, 200, 5, "ml", 30),
    ("fentanyl", "mcg", 100, 0.05, 2, "ml", 2),
    ("etamsylate", "mg", 250, 125, 250, "mg", 2),
])
def test_catalog_dose_variations(catalog, key, unit, dose, concentration, form, form_unit, expected):
    catalog[key] = dict(group="test", form_key="solution_iv", unit=unit,
                        default_dose=dose, forms=[form], form_unit=form_unit,
                        concentration_mg_ml=concentration)
    for scale in (0.5, 1, 2):
        order = OrderDTO(drug_key=key.lower(), dose_value=dose * scale, dose_unit=unit)
        assert BalanceCalculator.get_order_volumes(order)[1] == pytest.approx(expected * scale)


@pytest.mark.parametrize("concentration", [None, 0, "", -1, "invalid", float("nan"), float("inf")])
def test_legacy_volume_ratio_normalizes_units_without_concentration(catalog, concentration):
    catalog["drug"].update(default_dose=1, forms=[1], concentration_mg_ml=concentration)
    order = OrderDTO(drug_key="drug", dose_value=500, dose_unit="мкг")
    assert BalanceCalculator.get_order_volumes(order)[1] == 0.5
    order.dose_value, order.dose_unit = 1, "мг"
    assert BalanceCalculator.get_order_volumes(order)[1] == 1


@pytest.mark.parametrize("unit", ["ЕД", "IU", "шт", "мкг/кг", ""])
def test_unconvertible_dose_keeps_only_diluent(catalog, unit):
    order = OrderDTO(drug_key="drug", dose_value=500, dose_unit=unit, comment="NaCl 10 ml")
    assert BalanceCalculator.get_order_volumes(order) == (10, 0, "infusion")


def test_tablet_does_not_gain_volume_from_solution(catalog):
    order = OrderDTO(drug_key="drug", latin="T. TestDrug", dose_value=500, dose_unit="mg")
    assert BalanceCalculator.get_order_volumes(order)[1] == 0


@pytest.mark.parametrize("route", ["Ингаляционно", "ингаляционно", "spray"])
def test_inhaled_diluent_and_all_components_are_excluded(catalog, route):
    catalog["drug"].update(admin_type="bolus", is_multicomp=True)
    order = OrderDTO(drug_key="drug", latin="S. TestDrug - 2 ml + S. Other - 1 ml",
                     comment=f"NaCl 5 мл [ROUTE:{route}] [DUR:10]")
    assert BalanceCalculator.get_order_volumes(order)[:2] == (0, 0)


@pytest.mark.parametrize("diluent", ["", " + S. NaCl - 5 ml"])
def test_standard_input_keeps_selected_route(catalog, diluent):
    catalog["drug"]["admin_type"] = "bolus"
    order = OrderInputHandler.parse_input_to_dto(
        f"S. TestDrug 1 mg{diluent} [ROUTE:ингаляционно] [DUR:10] [KEY:drug]", 1,
    )
    assert order.comment.count("[ROUTE:ингаляционно]") == 1
    assert BalanceCalculator.get_order_volumes(order)[:2] == (0, 0)


def test_quick_input_uses_inhalation_default_unless_overridden(catalog):
    text = engine.build_prescription("drug 1")["result"]
    inhaled = OrderInputHandler.parse_input_to_dto(text, 1)
    assert "[ROUTE:Ингаляционно]" in inhaled.comment
    assert BalanceCalculator.get_order_volumes(inhaled)[:2] == (0, 0)
    other = OrderInputHandler.parse_input_to_dto(text + " [ROUTE:В/в струйно]", 1)
    assert BalanceCalculator.get_order_volumes(other)[:2] == (0, 2)


def test_dialog_preserves_micrograms_and_explicit_route(catalog):
    text = "S. TestDrug 500 мкг + S. NaCl - 5мл [DOSE:500] [UNIT:мкг] [ROUTE:{}] [DUR:10] [KEY:drug] [RU]"
    inhaled = OrderInputHandler.parse_input_to_dto(text.format("Ингаляционно"), 1)
    other = OrderInputHandler.parse_input_to_dto(text.format("В/в капельно"), 1)
    assert BalanceCalculator.get_order_volumes(inhaled)[:2] == (0, 0)
    assert BalanceCalculator.get_order_volumes(other)[:2] == (5, 1)


def test_exact_catalog_key_wins_over_similar_latin_name(catalog):
    catalog["GOMK"] = dict(group="test", form_key="solution_iv", concentration_mg_ml=200)
    catalog["other"] = dict(group="fluids", latin="Natrii")
    order = OrderDTO(drug_key="gomk", latin="S. Natrii oxybutiratis", dose_value=6000, dose_unit="мг",
                     comment="NaCl 200 мл")
    assert BalanceCalculator.get_order_volumes(order) == (200, 30, "infusion")


def test_order_sheet_totals_and_print_without_inhalations(catalog):
    start = datetime(2026, 1, 1, 8)
    end = start + timedelta(days=1)
    now = start + timedelta(hours=4, minutes=16)
    catalog["furo"] = dict(group="test", form_key="solution_iv", concentration_mg_ml=10)
    catalog["mix"] = dict(group="fluids", is_multicomp=True)
    catalog["saline"] = dict(group="fluids")

    def mark(hour, done=False, role="single"):
        return AdministrationDTO(
            planned_time=start.replace(hour=hour), is_committed=1,
            comment="nurse_executed" if done else "", cell_role=role,
            big_chain_id="mix" if role != "single" else None,
        )

    orders = [
        OrderDTO(comment="NaCl 200 мл", duration_min=30, is_committed=1, administrations=[mark(8, True)]),
        OrderDTO(comment="NaCl 10 мл", is_committed=1, administrations=[mark(20)]),
        OrderDTO(drug_key="mix", comment="Glucose 250 ml", duration_min=120, is_committed=1,
                 administrations=[mark(13, True, "start"), mark(14, False, "end")]),
        OrderDTO(drug_key="saline", dose_value=200, dose_unit="ml", is_committed=1),
        OrderDTO(drug_key="furo", dose_value=40, dose_unit="мг", comment="NaCl 10 мл", is_committed=1,
                 administrations=[mark(8, True), mark(13, True), mark(18)]),
        OrderDTO(drug_key="drug", dose_value=500, dose_unit="мкг", duration_min=10, is_committed=1,
                 comment="NaCl 5 мл [ROUTE:Ингаляционно] [DUR:10]", administrations=[mark(12, True), mark(20)]),
    ]
    totals = BalanceCalculator.calculate(orders, now, end, committed_orders=orders)
    assert (totals["current"]["infusion"], totals["current"]["preparats"]) == (220, 8)
    assert (totals["daily"]["infusion"], totals["daily"]["preparats"]) == (490, 12)
    report = build_print_balance_final(
        orders=orders, fluids=[], config={}, admission_id=1, start_dt=start, current_time=now, end_dt=end,
        remcard_service=SimpleNamespace(get_oral_intake_totals=lambda *a, **kw: {"current": 0, "daily": 650}),
    )
    assert (report["current"]["total"], report["full"]["total"]) == (228, 1152)
    assert report["in_hourly"][0]["preparats"] == 4
    assert report["in_hourly"][4]["preparats"] == report["in_hourly"][4]["infusion"] == 0
