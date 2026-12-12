"""Tests for the all-in price helpers (pricing.py)."""

from __future__ import annotations

from datetime import date, datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from custom_components.octopus_energy_it.pricing import (
    COMPONENTS,
    PriceOptions,
    all_in_price,
    arera_band,
    energy_component,
    italian_holidays,
    price_components,
    product_rates,
    to_float,
)

ROME = ZoneInfo("Europe/Rome")


def _options(**overrides) -> PriceOptions:
    values = {
        "losses_pct": 10.0,
        "network_eur_kwh": 0.03,
        "excise_eur_kwh": 0.02,
        "vat_pct": 10.0,
    }
    values.update(overrides)
    return PriceOptions.from_entry(SimpleNamespace(options=values))


class TestPriceOptions:
    def test_defaults_when_options_are_empty(self):
        options = PriceOptions.from_entry(SimpleNamespace(options={}))
        assert options.band_entity == "sensor.pun_fascia_corrente"
        assert options.pun_entities == {
            "F1": "sensor.pun_fascia_f1",
            "F2": "sensor.pun_fascia_f2",
            "F3": "sensor.pun_fascia_f3",
        }
        assert options.losses_pct == 10.2
        assert options.vat_pct == 10.0
        assert options.import_statistics is True
        assert options.self_consumption_entity == ""

    def test_reads_the_entry_options(self):
        options = PriceOptions.from_entry(
            SimpleNamespace(
                options={
                    "pun_band_entity": "sensor.band",
                    "vat_pct": "22",
                    "import_statistics": False,
                    "self_consumption_entity": "sensor.solar",
                }
            )
        )
        assert options.band_entity == "sensor.band"
        assert options.vat_pct == 22.0
        assert options.import_statistics is False
        assert options.self_consumption_entity == "sensor.solar"


class TestHolidaysAndBands:
    @pytest.mark.parametrize(
        ("year", "easter_monday"),
        [
            (2025, date(2025, 4, 21)),
            (2026, date(2026, 4, 6)),
            (2027, date(2027, 3, 29)),
        ],
    )
    def test_easter_monday(self, year, easter_monday):
        assert easter_monday in italian_holidays(year)

    def test_fixed_holidays(self):
        days = italian_holidays(2026)
        assert date(2026, 6, 2) in days
        assert date(2026, 12, 26) in days
        assert len(days) == 11

    @pytest.mark.parametrize(
        ("moment", "band"),
        [
            (datetime(2026, 11, 10, 9, 0, tzinfo=ROME), "F1"),  # Tuesday morning
            (datetime(2026, 11, 10, 18, 59, tzinfo=ROME), "F1"),
            (datetime(2026, 11, 10, 7, 30, tzinfo=ROME), "F2"),
            (datetime(2026, 11, 10, 19, 0, tzinfo=ROME), "F2"),
            (datetime(2026, 11, 10, 23, 0, tzinfo=ROME), "F3"),
            (datetime(2026, 11, 10, 6, 59, tzinfo=ROME), "F3"),
            (datetime(2026, 11, 14, 12, 0, tzinfo=ROME), "F2"),  # Saturday
            (datetime(2026, 11, 15, 12, 0, tzinfo=ROME), "F3"),  # Sunday
            (datetime(2026, 12, 8, 12, 0, tzinfo=ROME), "F3"),  # holiday, Tuesday
            (datetime(2026, 4, 6, 12, 0, tzinfo=ROME), "F3"),  # Easter Monday
        ],
    )
    def test_arera_band(self, moment, band):
        assert arera_band(moment) == band


class TestRates:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [("0,0133", 0.0133), ("0.5", 0.5), (1, 1.0), (None, None), ("x", None)],
    )
    def test_to_float(self, value, expected):
        assert to_float(value) == expected

    def test_variable_product(self):
        rates = product_rates(
            {"productType": "variable", "pricing": {"base": "0.0133"}}
        )
        assert rates == {"variable": True, "F1": 0.0133, "F2": 0.0133, "F3": 0.0133}

    def test_fixed_time_of_use_product(self):
        rates = product_rates(
            {
                "productType": "FIXED",
                "pricing": {"base": 0.12, "f2": 0.10, "f3": 0.08},
            }
        )
        assert rates == {"variable": False, "F1": 0.12, "F2": 0.10, "F3": 0.08}

    @pytest.mark.parametrize("product", [None, {}, {"pricing": {"base": None}}])
    def test_no_rates_without_a_base_price(self, product):
        assert product_rates(product) == {}


class TestPrices:
    def test_energy_component_variable_adds_losses_and_spread(self):
        rates = {"variable": True, "F1": 0.01, "F2": 0.01, "F3": 0.01}
        assert energy_component(rates, "F1", 0.10, 10.0) == pytest.approx(0.12)
        assert energy_component(rates, "F1", None, 10.0) is None

    def test_energy_component_fixed_is_the_band_rate(self):
        rates = {"variable": False, "F1": 0.12, "F2": 0.10, "F3": 0.08}
        assert energy_component(rates, "F3", None, 10.0) == 0.08

    def test_all_in_price_adds_charges_and_vat(self):
        assert all_in_price(0.12, _options()) == pytest.approx((0.12 + 0.05) * 1.1)
        assert all_in_price(None, _options()) is None

    @pytest.mark.parametrize("variable", [True, False])
    def test_components_add_up_to_the_all_in_price(self, variable):
        options = _options()
        rates = {"variable": variable, "F1": 0.015, "F2": 0.012, "F3": 0.011}
        pun = 0.11
        parts = price_components(rates, "F2", pun, options)
        assert set(parts) == set(COMPONENTS)
        expected = all_in_price(
            energy_component(rates, "F2", pun, options.losses_pct), options
        )
        assert sum(parts.values()) == pytest.approx(expected)
        if not variable:
            assert parts["spread"] == 0.0

    def test_components_need_the_pun_for_variable_products(self):
        rates = {"variable": True, "F1": 0.01, "F2": 0.01, "F3": 0.01}
        assert price_components(rates, "F1", None, _options()) is None
