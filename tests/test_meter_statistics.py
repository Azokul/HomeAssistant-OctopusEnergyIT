"""Tests for the daily-by-band meter statistics, price options and month sensors."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

from custom_components.octopus_energy_it import statistics as stats_mod
from custom_components.octopus_energy_it.config_flow import (
    OctopusEnergyITConfigFlow,
    OctopusEnergyITOptionsFlow,
)
from custom_components.octopus_energy_it.octopus_energy_it import OctopusEnergyIT
from custom_components.octopus_energy_it.pricing import PriceOptions
from custom_components.octopus_energy_it.sensor import (
    OctopusElectricityCurrentPriceSensor,
    OctopusMonthCostSensor,
    OctopusMonthForecastSensor,
)
from custom_components.octopus_energy_it.statistics import (
    StatisticsImporter,
    async_import_statistics,
    component_id,
    solar_savings_id,
    statistic_ids,
)

ROME = ZoneInfo("Europe/Rome")
ACCOUNT = "A-1234ABCD"


@pytest.fixture
def recorder():
    """Patch the recorder API; ``last`` holds what get_last_statistics returns."""
    state = SimpleNamespace(last={}, added=[])
    instance = MagicMock()

    async def _executor(func, *args):
        return state.last

    instance.async_add_executor_job = AsyncMock(side_effect=_executor)
    with (
        patch.object(stats_mod, "get_instance", return_value=instance),
        patch.object(
            stats_mod,
            "async_add_external_statistics",
            side_effect=lambda hass, meta, rows: state.added.append((meta, rows)),
        ),
        patch.object(
            stats_mod.dt_util,
            "now",
            create=True,
            return_value=datetime(2026, 11, 10, 12, 0, tzinfo=ROME),
        ),
    ):
        yield state


def _options(**overrides) -> PriceOptions:
    values = {"losses_pct": 10.0, "network_eur_kwh": 0.0, "excise_eur_kwh": 0.02}
    values.update(overrides)
    return PriceOptions.from_entry(SimpleNamespace(options=values))


def _day(day, bands):
    start = datetime(2026, 11, day, tzinfo=ROME)
    end = datetime(2026, 11, day + 1, tzinfo=ROME)
    return {"start": start, "end": end, "total": sum(bands.values()), "bands": bands}


FIXED_ACCOUNT = {
    "electricity_property_id": "prop",
    "electricity_pod": "IT001E",
    "current_electricity_product": {
        "productType": "FIXED",
        "pricing": {"base": 0.10, "f2": 0.08, "f3": 0.06},
    },
}


class TestStatisticIds:
    def test_ids_are_stable(self):
        assert statistic_ids(ACCOUNT) == (
            "octopus_energy_it:a_1234abcd_electricity_consumption",
            "octopus_energy_it:a_1234abcd_electricity_cost",
        )
        assert component_id(ACCOUNT, "iva") == "octopus_energy_it:a_1234abcd_cost_iva"
        assert solar_savings_id(ACCOUNT) == "octopus_energy_it:a_1234abcd_solar_savings"


class TestDailyByBandImport:
    async def test_imports_consumption_cost_and_parts(self, recorder):
        api = SimpleNamespace(
            fetch_daily_consumption_by_band=AsyncMock(
                return_value=[
                    _day(1, {"F1": 2.0, "F2": 1.0, "F3": 3.0}),
                    _day(2, {"F1": 1.0, "F2": 0.0, "F3": 1.0}),
                ]
            )
        )
        written = await async_import_statistics(
            SimpleNamespace(), api, ACCOUNT, FIXED_ACCOUNT, _options()
        )

        assert written == 2
        added = {meta["statistic_id"]: (meta, rows) for meta, rows in recorder.added}
        consumption_id, cost_id = statistic_ids(ACCOUNT)
        meta, rows = added[consumption_id]
        assert meta["name"] == f"Octopus {ACCOUNT} consumo rete"
        assert meta["unit_class"] == "energy"
        assert [row["sum"] for row in rows] == [6.0, 8.0]

        meta, rows = added[cost_id]
        assert meta["name"] == f"Octopus {ACCOUNT} costo energia"
        day1 = (2 * 0.12 + 1 * 0.10 + 3 * 0.08) * 1.1
        day2 = (1 * 0.12 + 1 * 0.08) * 1.1
        assert rows[0]["state"] == pytest.approx(day1, abs=1e-4)
        assert rows[1]["sum"] == pytest.approx(day1 + day2, abs=1e-4)

        parts = [
            added[component_id(ACCOUNT, key)][1][-1]["sum"]
            for key in ("energia", "spread", "rete", "accise", "iva")
        ]
        assert sum(parts) == pytest.approx(day1 + day2, abs=1e-3)

    async def test_nothing_without_property_or_pod(self, recorder):
        api = SimpleNamespace(fetch_daily_consumption_by_band=AsyncMock())
        assert (
            await async_import_statistics(
                SimpleNamespace(), api, ACCOUNT, {}, _options()
            )
            == 0
        )
        api.fetch_daily_consumption_by_band.assert_not_awaited()

    async def test_reading_based_import_leaves_electricity_to_it(self, recorder):
        account = {
            "electricity_readings": [
                {"readAt": "2026-11-01T00:00:00+01:00", "value": 100.0},
                {"readAt": "2026-11-02T00:00:00+01:00", "value": 110.0},
            ],
            "electricity_consumption_charge": 0.2,
            "gas_readings": [
                {"readingDate": "2026-09-01", "value": 1000.0},
                {"readingDate": "2026-10-01", "value": 1040.5},
            ],
        }
        hass = SimpleNamespace(config=SimpleNamespace(currency="EUR"))
        await StatisticsImporter(hass).async_import_account(
            ACCOUNT, account, daily_by_band=True
        )
        assert [meta["statistic_id"] for meta, _ in recorder.added] == [
            "octopus_energy_it:a_1234abcd_gas_consumption"
        ]


class TestDailyConsumptionClient:
    async def test_parses_bands_and_drops_duplicate_days(self):
        api = OctopusEnergyIT("a@example.com", "pw")

        def node(start, end, value, f1):
            return {
                "node": {
                    "value": value,
                    "startAt": start,
                    "endAt": end,
                    "source": "SMART",
                    "metaData": {
                        "statistics": [
                            {"label": "F1", "value": f1},
                            {"label": "OTHER", "value": "9"},
                        ]
                    },
                }
            }

        response = {
            "data": {
                "property": {
                    "measurements": {
                        "edges": [
                            node(
                                "2026-11-02T00:00:00+01:00",
                                "2026-11-03T00:00:00+01:00",
                                "5",
                                "5",
                            ),
                            node(
                                "2026-11-01T00:00:00+01:00",
                                "2026-11-02T00:00:00+01:00",
                                "3",
                                "1",
                            ),
                            node(
                                "2026-11-01T00:00:00+01:00",
                                "2026-11-02T00:00:00+01:00",
                                "4",
                                "2",
                            ),
                        ]
                    }
                }
            }
        }
        with patch.object(api, "_execute_graphql", AsyncMock(return_value=response)):
            days = await api.fetch_daily_consumption_by_band(
                "prop", "pod", "2026-11-01", "2026-11-03"
            )
        assert [day["total"] for day in days] == [4.0, 5.0]
        assert days[0]["bands"] == {"F1": 2.0}

    async def test_errors_give_no_days(self):
        api = OctopusEnergyIT("a@example.com", "pw")
        with patch.object(
            api, "_execute_graphql", AsyncMock(return_value={"errors": [{}]})
        ):
            assert await api.fetch_daily_consumption_by_band("p", "pod", "a", "b") == []


class TestOptionsFlow:
    def test_config_flow_offers_the_options_flow(self):
        flow = OctopusEnergyITConfigFlow.async_get_options_flow(SimpleNamespace())
        assert isinstance(flow, OctopusEnergyITOptionsFlow)

    async def test_shows_the_pricing_form(self):
        flow = OctopusEnergyITOptionsFlow()
        flow.config_entry = SimpleNamespace(options={})
        result = await flow.async_step_init()
        assert result["type"] == "form"
        assert result["step_id"] == "pricing"

    async def test_saving_keeps_the_other_options(self):
        flow = OctopusEnergyITOptionsFlow()
        flow.config_entry = SimpleNamespace(
            options={
                "smart_charging_discount": 20,
                "vat_pct": 22.0,
                "self_consumption_entity": "sensor.old",
            }
        )
        result = await flow.async_step_pricing({"vat_pct": 10.0})
        assert result["type"] == "create_entry"
        # The discount set by the number entity survives; a cleared optional
        # entity is removed.
        assert result["data"] == {"smart_charging_discount": 20, "vat_pct": 10.0}


def _coordinator(account_data):
    return SimpleNamespace(data={ACCOUNT: account_data}, last_update_success=True)


class TestSensors:
    def test_unique_ids_are_unchanged(self):
        coordinator = _coordinator(FIXED_ACCOUNT)
        entry = SimpleNamespace(entry_id="e1", runtime_data=None)
        assert (
            OctopusElectricityCurrentPriceSensor(
                ACCOUNT, coordinator, _options()
            )._attr_unique_id
            == f"octopus_{ACCOUNT}_electricity_current_price"
        )
        assert (
            OctopusMonthCostSensor(ACCOUNT, coordinator, entry)._attr_unique_id
            == f"octopus_{ACCOUNT}_electricity_month_cost"
        )
        assert (
            OctopusMonthForecastSensor(ACCOUNT, coordinator, entry)._attr_unique_id
            == f"octopus_{ACCOUNT}_electricity_month_forecast"
        )

    def test_month_sensors_read_the_runtime_summary(self):
        summary = {"spent": 12.5, "forecast": 40.1, "kwh": 50.0, "days_counted": 9}
        entry = SimpleNamespace(
            entry_id="e1",
            runtime_data=SimpleNamespace(month_summary={ACCOUNT: summary}),
        )
        coordinator = _coordinator(FIXED_ACCOUNT)
        spent = OctopusMonthCostSensor(ACCOUNT, coordinator, entry)
        forecast = OctopusMonthForecastSensor(ACCOUNT, coordinator, entry)
        assert spent.native_value == 12.5
        assert forecast.native_value == 40.1
        assert spent.extra_state_attributes == {"kwh": 50.0, "days_counted": 9}

    def test_current_price_uses_the_band_sensor(self):
        states = {
            "sensor.pun_fascia_corrente": SimpleNamespace(state="F2"),
        }
        sensor = OctopusElectricityCurrentPriceSensor(
            ACCOUNT, _coordinator(FIXED_ACCOUNT), _options()
        )
        sensor.hass = SimpleNamespace(states=SimpleNamespace(get=states.get))
        assert sensor.native_value == pytest.approx((0.08 + 0.02) * 1.1)
        assert sensor.extra_state_attributes["band"] == "F2"

    def test_current_price_of_a_variable_product_needs_the_pun(self):
        account = {
            "current_electricity_product": {
                "productType": "VARIABLE",
                "pricing": {"base": 0.01},
            }
        }
        states = {
            "sensor.pun_fascia_corrente": SimpleNamespace(state="F1"),
            "sensor.pun_fascia_f1": SimpleNamespace(state="0.10"),
        }
        sensor = OctopusElectricityCurrentPriceSensor(
            ACCOUNT, _coordinator(account), _options()
        )
        sensor.hass = SimpleNamespace(states=SimpleNamespace(get=states.get))
        assert sensor.native_value == pytest.approx((0.10 * 1.1 + 0.01 + 0.02) * 1.1)


def test_runtime_data_has_month_summary():
    from custom_components.octopus_energy_it.coordinator import (
        OctopusEnergyITRuntimeData,
    )

    runtime = OctopusEnergyITRuntimeData(
        api=None,
        coordinator=None,
        account_number=ACCOUNT,
        account_numbers=[ACCOUNT],
        public_products_coordinator=None,
    )
    assert runtime.month_summary == {}
