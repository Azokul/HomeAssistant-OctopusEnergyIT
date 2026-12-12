"""Long-term statistics with the real reading dates.

Meter readings reach the API days after the energy was used, so an entity
state changes on the day of the poll, not of the consumption. To give the
Energy dashboard the right days, the cumulative readings are imported as
external statistics: the consumption between two readings is booked at the
start of the period it belongs to (local midnight of the earlier reading).

Charging sessions of EVs and chargers are imported the same way, as hourly
rows: smart and boost kWh, and an estimated Intelligent Octopus saving.

Imports are incremental and idempotent: only periods after the last stored
statistic are written, continuing from its ``sum``. Home Assistant updates,
rather than duplicates, a statistic written again for the same start.

Daily consumption by ARERA band
-------------------------------
When the "import statistics" price option is on (the default), the grid
consumption and its cost come instead from the meter's daily intervals, which
Octopus splits by band (F1/F2/F3), one or two days late. Each day is one row
at local midnight, written to the same statistic IDs as above
(``<account>_electricity_consumption`` and ``<account>_electricity_cost``),
so the two sources never write the same series at once:

- consumption: kWh from the grid;
- cost: each band's kWh times the all-in price of that band (PUN monthly
  average of the band for variable products, the band rate for fixed ones,
  plus network charges, excise and VAT from the options). The fixed annual
  charge is not included;
- ``<account>_cost_<part>``: the same cost split into energia, spread, rete,
  accise and iva (see ``pricing.COMPONENTS``);
- ``<account>_solar_savings``: hourly self-consumption priced at the band of
  each hour (holidays included).

For past months the PUN band average comes from the recorder's long-term
statistics of the PUN sensors (their value at the end of each month). Days
whose PUN is unknown get no cost, so the cost series may start later than the
consumption series.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
import itertools
import logging
import re
from typing import Any

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .const import DOMAIN, STATISTICS_BACKFILL_DAYS
from .pricing import (
    BANDS,
    COMPONENTS,
    PriceOptions,
    all_in_price,
    arera_band,
    energy_component,
    price_components,
    product_rates,
    to_float,
)

_LOGGER = logging.getLogger(__name__)

ELECTRICITY = "electricity_consumption"
ELECTRICITY_COST = "electricity_cost"
GAS = "gas_consumption"
SMART_CHARGING = "smart_charging"
BOOST_CHARGING = "boost_charging"
SMART_CHARGING_SAVING = "smart_charging_saving"

_NAMES = {
    ELECTRICITY: "Octopus {account} electricity consumption",
    ELECTRICITY_COST: "Octopus {account} electricity cost",
    GAS: "Octopus {account} gas consumption",
    SMART_CHARGING: "Octopus {account} smart charging",
    BOOST_CHARGING: "Octopus {account} boost charging",
    SMART_CHARGING_SAVING: "Octopus {account} estimated smart charging saving",
}

# Session types of SmartFlexChargingSession.type
_SESSION_TYPES = {SMART_CHARGING: "SMART", BOOST_CHARGING: "BOOST"}

_HOUR = timedelta(hours=1)


@dataclass(frozen=True)
class Cursor:
    """Last stored statistic of a series: its start and cumulative sum."""

    start: datetime | None = None
    sum: float = 0.0


def _object_id(value: str) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", value.lower()).strip("_")


def statistic_id(account_number: str, kind: str) -> str:
    """Return the external statistic ID, e.g. ``octopus_energy_it:a_1234_gas_consumption``."""
    return f"{DOMAIN}:{_object_id(account_number)}_{kind}"


def device_series(account_number: str, device_id: str) -> str:
    """Return the series prefix of a device, used in place of an account number."""
    return f"{_object_id(account_number)}_{_object_id(device_id)}"


def _floor_hour(moment: datetime) -> datetime:
    return moment.replace(minute=0, second=0, microsecond=0)


def session_hours(
    sessions: Iterable[dict[str, Any]],
    session_type: str,
    after: datetime | None,
    *,
    now: datetime | None = None,
) -> dict[datetime, float]:
    """Spread the kWh of finished sessions over the UTC hours they lasted.

    Only sessions of *session_type* that ended (and are not already stored,
    i.e. whose last hour is after *after*) count. Each session's energy is
    split in proportion to its overlap with every hour. The share of a new
    session that falls on or before *after* (already written) moves to the
    first free hour, so no energy is lost.
    """
    now = now or dt_util.utcnow()
    hours: dict[datetime, float] = defaultdict(float)
    for session in sessions:
        if session.get("type") != session_type:
            continue
        start = dt_util.parse_datetime(session.get("start") or "")
        end = dt_util.parse_datetime(session.get("end") or "")
        energy = session.get("energy_kwh")
        if start is None or end is None or energy is None or end > now:
            continue
        start, end = dt_util.as_utc(start), dt_util.as_utc(end)
        last_hour = _floor_hour(max(start, end - timedelta(microseconds=1)))
        if after is not None and last_hour <= after:
            continue  # imported on an earlier run
        first_free = after + _HOUR if after is not None else None
        duration = (end - start).total_seconds()
        hour = _floor_hour(start)
        while hour <= last_hour:
            if duration > 0:
                overlap = min(end, hour + _HOUR) - max(start, hour)
                share = float(energy) * overlap.total_seconds() / duration
            else:
                share = float(energy)
            target = max(hour, first_free) if first_free is not None else hour
            hours[target] += share
            hour += _HOUR
    return dict(hours)


def hourly_rows(
    hours: dict[datetime, float], cursor: Cursor, *, multiplier: float = 1.0
) -> tuple[list[dict[str, Any]], Cursor]:
    """Turn per-hour amounts into cumulative statistic rows after *cursor*."""
    rows: list[dict[str, Any]] = []
    running = cursor.sum
    for hour in sorted(hours):
        if cursor.start is not None and hour <= cursor.start:
            continue
        running += hours[hour] * multiplier
        rows.append({"start": hour, "sum": round(running, 4)})
    last_start = rows[-1]["start"] if rows else cursor.start
    return rows, Cursor(last_start, running)


def period_rows(
    points: Iterable[tuple[datetime, float]],
    cursor: Cursor,
    *,
    multiplier: float = 1.0,
) -> tuple[list[dict[str, Any]], Cursor]:
    """Turn cumulative readings into statistic rows after *cursor*.

    *points* are ``(read_at, register_value)`` pairs. Each consecutive pair
    yields one row booked at the local start of day of the earlier reading,
    with ``sum`` continuing from the cursor. A register that goes backwards
    (meter replaced or reset) contributes zero. *multiplier* converts the
    consumption, e.g. into a cost.
    """
    ordered = sorted(points, key=lambda point: point[0])
    rows: list[dict[str, Any]] = []
    running = cursor.sum
    for (prev_at, prev_value), (_at, value) in itertools.pairwise(ordered):
        start = dt_util.as_utc(dt_util.start_of_local_day(dt_util.as_local(prev_at)))
        if cursor.start is not None and start <= cursor.start:
            continue
        running += max(0.0, value - prev_value) * multiplier
        # The state is the meter register for consumption, the total for cost.
        state = value if multiplier == 1.0 else round(running, 4)
        row = {"start": start, "sum": round(running, 4), "state": state}
        if rows and rows[-1]["start"] == start:
            rows[-1] = row  # several readings on one day: one daily row
        else:
            rows.append(row)
    last_start = rows[-1]["start"] if rows else cursor.start
    return rows, Cursor(last_start, running)


def readings_to_points(
    readings: Iterable[dict[str, Any]], *, date_key: str
) -> list[tuple[datetime, float]]:
    """Return ``(read_at, value)`` pairs from processed reading dicts."""
    points = []
    for reading in readings:
        raw_date, value = reading.get(date_key), reading.get("value")
        if not isinstance(raw_date, str) or value is None:
            continue
        if "T" in raw_date:
            read_at = dt_util.parse_datetime(raw_date)
        else:  # date only (gas readings): local midnight of that day
            parsed_date = dt_util.parse_date(raw_date)
            read_at = dt_util.start_of_local_day(parsed_date) if parsed_date else None
        if read_at is None:
            continue
        points.append((dt_util.as_utc(read_at), float(value)))
    return points


class StatisticsImporter:
    """Import the statistics of one config entry, remembering each cursor."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Start with no cached cursors; they are read from the recorder once."""
        self._hass = hass
        self._cursors: dict[str, Cursor] = {}

    async def _cursor(self, stat_id: str) -> Cursor:
        if (cursor := self._cursors.get(stat_id)) is not None:
            return cursor
        last = await get_instance(self._hass).async_add_executor_job(
            get_last_statistics, self._hass, 1, stat_id, True, {"sum"}
        )
        rows = (last or {}).get(stat_id) or []
        cursor = Cursor()
        if rows:
            row = rows[0]
            cursor = Cursor(dt_util.utc_from_timestamp(row["start"]), row["sum"] or 0.0)
        self._cursors[stat_id] = cursor
        return cursor

    async def async_import(
        self,
        account_number: str,
        kind: str,
        points: list[tuple[datetime, float]],
        *,
        unit: str,
        unit_class: str | None,
        multiplier: float = 1.0,
    ) -> int:
        """Import new rows of one series; return how many were written."""
        stat_id = statistic_id(account_number, kind)
        rows, cursor = period_rows(
            points, await self._cursor(stat_id), multiplier=multiplier
        )
        return self._write(
            stat_id,
            _NAMES[kind].format(account=account_number),
            rows,
            cursor,
            unit=unit,
            unit_class=unit_class,
        )

    def _write(
        self,
        stat_id: str,
        name: str,
        rows: list[dict[str, Any]],
        cursor: Cursor,
        *,
        unit: str,
        unit_class: str | None,
    ) -> int:
        if not rows:
            return 0
        metadata = StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=name,
            source=DOMAIN,
            statistic_id=stat_id,
            unit_class=unit_class,
            unit_of_measurement=unit,
        )
        async_add_external_statistics(
            self._hass, metadata, [StatisticData(**row) for row in rows]
        )
        self._cursors[stat_id] = cursor
        _LOGGER.debug("Imported %d rows into %s", len(rows), stat_id)
        return len(rows)

    async def async_import_charging(
        self,
        account_number: str,
        device: dict[str, Any],
        *,
        price: float | None,
        discount: float,
    ) -> None:
        """Import smart and boost kWh of a device and the estimated saving.

        The saving is smart kWh x energy price x *discount* (a fraction): an
        estimate, since Octopus bills the lower of the device and meter kWh.
        It needs a single-rate *price*; no saving is imported without one.
        """
        sessions = device.get("chargingSessions") or []
        if not sessions:
            return
        series = device_series(account_number, device["id"])
        label = device.get("name") or account_number
        for kind, session_type in _SESSION_TYPES.items():
            stat_id = statistic_id(series, kind)
            cursor = await self._cursor(stat_id)
            rows, cursor = hourly_rows(
                session_hours(sessions, session_type, cursor.start), cursor
            )
            self._write(
                stat_id,
                _NAMES[kind].format(account=label),
                rows,
                cursor,
                unit="kWh",
                unit_class="energy",
            )

        if price is None or discount <= 0:
            return
        stat_id = statistic_id(series, SMART_CHARGING_SAVING)
        cursor = await self._cursor(stat_id)
        rows, cursor = hourly_rows(
            session_hours(sessions, "SMART", cursor.start),
            cursor,
            multiplier=price * discount,
        )
        self._write(
            stat_id,
            _NAMES[SMART_CHARGING_SAVING].format(account=label),
            rows,
            cursor,
            unit=self._hass.config.currency,
            unit_class=None,
        )

    async def async_import_account(
        self,
        account_number: str,
        account: dict[str, Any],
        *,
        smart_charging_discount: float = 0.0,
        daily_by_band: bool = False,
    ) -> None:
        """Import the electricity, gas and charging statistics of an account.

        *smart_charging_discount* is the Intelligent Octopus discount as a
        fraction (0.3 for 30 %). With *daily_by_band* the electricity
        consumption and cost series are left to ``async_import_statistics``
        (daily intervals split by band), which writes the same statistic IDs.
        """
        electricity = readings_to_points(
            account.get("electricity_readings") or [], date_key="readAt"
        )
        if electricity and not daily_by_band:
            await self.async_import(
                account_number,
                ELECTRICITY,
                electricity,
                unit="kWh",
                unit_class="energy",
            )
            price = _flat_electricity_price(account)
            if price is not None:
                await self.async_import(
                    account_number,
                    ELECTRICITY_COST,
                    electricity,
                    unit=self._hass.config.currency,
                    unit_class=None,
                    multiplier=price,
                )

        gas = readings_to_points(
            account.get("gas_readings") or [], date_key="readingDate"
        )
        if gas:
            await self.async_import(
                account_number, GAS, gas, unit="m³", unit_class="volume"
            )

        price = _flat_electricity_price(account)
        for device in account.get("devices") or []:
            if isinstance(device, dict) and device.get("id"):
                await self.async_import_charging(
                    account_number,
                    device,
                    price=price,
                    discount=smart_charging_discount,
                )


def _flat_electricity_price(account: dict[str, Any]) -> float | None:
    """Return the €/kWh price of a single-rate tariff, else None.

    Daily readings cannot be split by time band, so no cost is imported for
    time-of-use (F1/F2/F3) tariffs rather than an inaccurate one.
    """
    product = account.get("current_electricity_product") or {}
    if product.get("isTimeOfUse"):
        return None
    price = account.get("electricity_consumption_charge")
    try:
        return float(price) if price is not None else None
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Daily consumption by ARERA band, its cost, cost split and solar savings
# ---------------------------------------------------------------------------


def statistic_ids(account_number: str) -> tuple[str, str]:
    """Consumption and cost statistic IDs of an account (shared with above)."""
    return (
        statistic_id(account_number, ELECTRICITY),
        statistic_id(account_number, ELECTRICITY_COST),
    )


async def _last_stat(
    hass: HomeAssistant, statistic_id: str
) -> tuple[datetime | None, float]:
    """Start and running sum of the newest row of a statistic."""
    last = await get_instance(hass).async_add_executor_job(
        get_last_statistics, hass, 1, statistic_id, True, {"sum"}
    )
    rows = last.get(statistic_id) or []
    if not rows:
        return None, 0.0
    return dt_util.utc_from_timestamp(rows[0]["start"]), float(
        rows[0].get("sum") or 0.0
    )


async def _pun_by_month(
    hass: HomeAssistant, options: PriceOptions, months: set[tuple[int, int]]
) -> dict[tuple[int, int], dict[str, float]]:
    """PUN band averages per month.

    The PUN sensors carry the month-to-date average, so the current month uses
    their state and past months use the last daily mean of that month.
    """
    today = dt_util.now().date()
    result: dict[tuple[int, int], dict[str, float]] = {}
    current = (today.year, today.month)
    if current in months:
        values = {}
        for band, entity_id in options.pun_entities.items():
            state = hass.states.get(entity_id)
            value = to_float(state.state) if state else None
            if value is not None:
                values[band] = value
        if len(values) == len(BANDS):
            result[current] = values

    past = sorted(m for m in months if m != current)
    if not past:
        return result
    first = past[0]
    start = dt_util.start_of_local_day(date(first[0], first[1], 1))
    end = dt_util.start_of_local_day(date(today.year, today.month, 1))
    ids = set(options.pun_entities.values())
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period, hass, start, end, ids, "day", None, {"mean"}
    )
    for band, entity_id in options.pun_entities.items():
        for row in stats.get(entity_id) or []:
            when = dt_util.as_local(dt_util.utc_from_timestamp(row["start"]))
            if row.get("mean") is None:
                continue
            # Rows are in time order: the last one of each month wins
            result.setdefault((when.year, when.month), {})[band] = float(row["mean"])
    return {m: v for m, v in result.items() if len(v) == len(BANDS)}


def component_id(account_number: str, key: str) -> str:
    """External statistic id of one part of the cost (see pricing.COMPONENTS)."""
    return statistic_id(account_number, f"cost_{key}")


def solar_savings_id(account_number: str) -> str:
    """External statistic id of the money saved by solar self-consumption."""
    return statistic_id(account_number, "solar_savings")


async def async_import_solar_savings(
    hass: HomeAssistant, account_number: str, account_data: dict, options: PriceOptions
) -> int:
    """Price each hour of solar self-consumption at that hour's band.

    Reads the hourly statistics of the self-consumption sensor set in the
    options, takes the ARERA band of each hour (holidays included), and writes
    ``octopus_energy_it:<account>_solar_savings`` in €: what that energy would
    have cost from the grid at the all-in price. Backfills as far as both the
    sensor's statistics and the PUN history go.
    """
    entity = options.self_consumption_entity
    rates = product_rates(account_data.get("current_electricity_product"))
    if not entity or not rates:
        return 0
    stat_id = solar_savings_id(account_number)
    last_start, running = await _last_stat(hass, stat_id)
    now = dt_util.now()
    end = now.replace(minute=0, second=0, microsecond=0)  # complete hours only
    start = (
        last_start + timedelta(hours=1)
        if last_start
        else dt_util.start_of_local_day(
            now.date() - timedelta(days=STATISTICS_BACKFILL_DAYS)
        )
    )
    if start >= end:
        return 0
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period, hass, start, end, {entity}, "hour", None, {"change"}
    )
    hours = [r for r in stats.get(entity) or [] if r.get("change") is not None]
    if not hours:
        return 0
    pun = {}
    if rates.get("variable"):
        months = set()
        for r in hours:
            when = dt_util.as_local(dt_util.utc_from_timestamp(r["start"]))
            months.add((when.year, when.month))
        pun = await _pun_by_month(hass, options, months)

    rows: list[StatisticData] = []
    for r in hours:
        when = dt_util.as_local(dt_util.utc_from_timestamp(r["start"]))
        kwh = max(float(r["change"]), 0.0)  # a reset can show up as negative
        band = arera_band(when)
        price = all_in_price(
            energy_component(
                rates,
                band,
                pun.get((when.year, when.month), {}).get(band),
                options.losses_pct,
            ),
            options,
        )
        if price is None:
            if rows or last_start:
                break  # keep the running sum gap-free; retry from here next run
            continue  # before the first priced hour: the series starts later
        saved = kwh * price
        running += saved
        rows.append(
            StatisticData(start=when, state=round(saved, 4), sum=round(running, 4))
        )
    if not rows:
        return 0
    async_add_external_statistics(
        hass,
        StatisticMetaData(
            source=DOMAIN,
            statistic_id=stat_id,
            name=f"Octopus {account_number} risparmio solare",
            unit_of_measurement="EUR",
            unit_class=None,
            has_sum=True,
            mean_type=StatisticMeanType.NONE,
        ),
        rows,
    )
    _LOGGER.info("Imported %d hours of solar savings for %s", len(rows), account_number)
    return len(rows)


async def async_month_summary(
    hass: HomeAssistant, account_number: str, account_data: dict
) -> dict | None:
    """Spending so far this month and the month-end forecast.

    Built from the imported daily statistics, so it covers the days the meter
    has reported (usually up to two days ago). The forecast scales the average
    of those days to the whole month. Both include Octopus' fixed annual charge,
    pro rata; distribution and system fixed fees on the bill are not included.
    """
    consumption_id, cost_id = statistic_ids(account_number)
    now = dt_util.now()
    month_start = dt_util.start_of_local_day(now.date().replace(day=1))
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        month_start,
        None,
        {consumption_id, cost_id},
        "day",
        None,
        {"change"},
    )
    cost_rows = [r for r in stats.get(cost_id) or [] if r.get("change") is not None]
    kwh_rows = [
        r for r in stats.get(consumption_id) or [] if r.get("change") is not None
    ]
    if not cost_rows:
        return None

    days_in_month = (
        (month_start.replace(day=28) + timedelta(days=4)).replace(day=1) - month_start
    ).days
    days = len(cost_rows)
    last_day = dt_util.as_local(
        dt_util.utc_from_timestamp(cost_rows[-1]["start"])
    ).date()
    energy_cost = sum(r["change"] for r in cost_rows)
    kwh = sum(r["change"] for r in kwh_rows)

    product = account_data.get("current_electricity_product") or {}
    annual = to_float((product.get("pricing") or {}).get("annualStandingCharge")) or 0.0
    fixed_per_day = annual / 365

    spent = energy_cost + fixed_per_day * days
    forecast = (energy_cost / days + fixed_per_day) * days_in_month
    return {
        "spent": round(spent, 2),
        "forecast": round(forecast, 2),
        "energy_cost": round(energy_cost, 2),
        "fixed_cost": round(fixed_per_day * days, 2),
        "kwh": round(kwh, 1),
        "days_counted": days,
        "days_in_month": days_in_month,
        "last_day": last_day.isoformat(),
        "average_per_day": round(energy_cost / days + fixed_per_day, 2),
        "average_kwh_per_day": round(kwh / days, 1) if days else None,
    }


def _day_bands(day: dict) -> dict[str, float]:
    """KWh of each band of a day; all in F1 when the API gives no split."""
    return day["bands"] or {"F1": day["total"]}


def _day_cost(
    day: dict, rates: dict, month_pun: dict[str, float], options: PriceOptions
) -> float | None:
    """All-in cost of a day, or None if a band has no price (PUN unknown)."""
    cost = 0.0
    for band, kwh in _day_bands(day).items():
        price = all_in_price(
            energy_component(rates, band, month_pun.get(band), options.losses_pct),
            options,
        )
        if price is None:
            return None
        cost += kwh * price
    return cost


def _day_cost_parts(
    day: dict, rates: dict, month_pun: dict[str, float], options: PriceOptions
) -> dict[str, float] | None:
    """Cost of a day split into pricing.COMPONENTS, or None if not priced."""
    totals = dict.fromkeys(COMPONENTS, 0.0)
    for band, kwh in _day_bands(day).items():
        per_kwh = price_components(rates, band, month_pun.get(band), options)
        if per_kwh is None:
            return None
        for key in COMPONENTS:
            totals[key] += kwh * per_kwh[key]
    return totals


async def async_import_statistics(
    hass: HomeAssistant,
    api,
    account_number: str,
    account_data: dict,
    options: PriceOptions,
) -> int:
    """Add the days not yet imported; returns how many days were written."""
    property_id = account_data.get("electricity_property_id")
    pod = account_data.get("electricity_pod")
    if not property_id or not pod:
        return 0

    consumption_id, cost_id = statistic_ids(account_number)
    last_start, consumption_sum = await _last_stat(hass, consumption_id)
    cost_last_start, cost_sum = await _last_stat(hass, cost_id)
    # Cost split into its parts (energy, spread, network, excise, VAT)
    part_ids = {k: component_id(account_number, k) for k in COMPONENTS}
    part_last = {}
    for key, sid in part_ids.items():
        part_last[key] = await _last_stat(hass, sid)

    today = dt_util.now().date()
    backfill_day = today - timedelta(days=STATISTICS_BACKFILL_DAYS)

    def _next_day(last: datetime | None) -> date:
        return (
            dt_util.as_local(last).date() + timedelta(days=1) if last else backfill_day
        )

    # The cost series can lag behind (PUN not known yet), so fetch from the
    # oldest of them and skip what each series already has
    start_day = min(
        _next_day(last_start),
        _next_day(cost_last_start),
        *(_next_day(last) for last, _ in part_last.values()),
    )
    if start_day >= today:
        return 0

    days = await api.fetch_daily_consumption_by_band(
        property_id, pod, start_day.isoformat(), today.isoformat()
    )
    days = [
        d for d in days if d["start"].date() >= start_day and d["end"].date() <= today
    ]
    if not days:
        return 0

    rates = product_rates(account_data.get("current_electricity_product"))
    pun = (
        await _pun_by_month(
            hass, options, {(d["start"].year, d["start"].month) for d in days}
        )
        if rates.get("variable")
        else {}
    )

    consumption_rows: list[StatisticData] = []
    cost_rows: list[StatisticData] = []
    part_rows: dict[str, list[StatisticData]] = {k: [] for k in COMPONENTS}
    part_sums = {k: s for k, (_, s) in part_last.items()}
    parts_ok = bool(rates)
    for day in days:
        start = dt_util.start_of_local_day(day["start"].date())
        if not last_start or start > last_start:
            consumption_sum += day["total"]
            consumption_rows.append(
                StatisticData(start=start, state=day["total"], sum=consumption_sum)
            )

        # Parts of the cost, each with its own running sum
        if parts_ok:
            totals = _day_cost_parts(
                day, rates, pun.get((start.year, start.month), {}), options
            )
            for key in COMPONENTS:
                last = part_last[key][0]
                if last and start <= last:
                    continue
                if totals is None:
                    if part_rows[key] or last:
                        parts_ok = False  # no gaps in a running sum
                    continue
                part_sums[key] += totals[key]
                part_rows[key].append(
                    StatisticData(
                        start=start,
                        state=round(totals[key], 4),
                        sum=round(part_sums[key], 4),
                    )
                )

        if not rates or (cost_last_start and start <= cost_last_start):
            continue
        cost = _day_cost(day, rates, pun.get((start.year, start.month), {}), options)
        if cost is None:
            if cost_rows or cost_last_start:
                # A gap in the middle would make the running sum wrong: stop
                # here and retry from this day on the next run
                rates = {}
            # Before the first priced day: the series simply starts later
            continue
        cost_sum += cost
        cost_rows.append(
            StatisticData(start=start, state=round(cost, 4), sum=round(cost_sum, 4))
        )

    names = {
        "energia": "energia (PUN e perdite)",
        "spread": "spread Octopus",
        "rete": "oneri di rete",
        "accise": "accise",
        "iva": "IVA",
    }
    for key, rows in part_rows.items():
        if rows:
            async_add_external_statistics(
                hass,
                StatisticMetaData(
                    source=DOMAIN,
                    statistic_id=part_ids[key],
                    name=f"Octopus {account_number} costo: {names[key]}",
                    unit_of_measurement="EUR",
                    unit_class=None,
                    has_sum=True,
                    mean_type=StatisticMeanType.NONE,
                ),
                rows,
            )
    if not consumption_rows and not cost_rows:
        return max((len(r) for r in part_rows.values()), default=0)
    if consumption_rows:
        async_add_external_statistics(
            hass,
            StatisticMetaData(
                source=DOMAIN,
                statistic_id=consumption_id,
                name=f"Octopus {account_number} consumo rete",
                unit_of_measurement="kWh",
                unit_class="energy",
                has_sum=True,
                mean_type=StatisticMeanType.NONE,
            ),
            consumption_rows,
        )
    if cost_rows:
        async_add_external_statistics(
            hass,
            StatisticMetaData(
                source=DOMAIN,
                statistic_id=cost_id,
                name=f"Octopus {account_number} costo energia",
                unit_of_measurement="EUR",
                unit_class=None,
                has_sum=True,
                mean_type=StatisticMeanType.NONE,
            ),
            cost_rows,
        )
    _LOGGER.info(
        "Imported %d days of consumption and %d days of cost for %s (up to %s)",
        len(consumption_rows),
        len(cost_rows),
        account_number,
        days[-1]["start"].date(),
    )
    return max(len(consumption_rows), len(cost_rows))
