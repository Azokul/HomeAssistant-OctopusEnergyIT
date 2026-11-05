"""Import Octopus daily consumption and its cost as long-term statistics.

Octopus Italy publishes the smart meter's consumption once a day, one or two
days late, split by ARERA band (F1/F2/F3). Each day is written as one hourly
statistic at local midnight, so the Energy dashboard and statistics cards can
compare it with the real-time meter (inverter, clamp) day by day:

- ``octopus_energy_it:<account>_electricity_consumption``: kWh from the grid
- ``octopus_energy_it:<account>_electricity_cost``: variable cost in €, i.e.
  each band's kWh times the all-in price of that band (PUN monthly average of
  the band for variable products, the band rate for fixed ones, plus charges,
  excise and VAT from the options). The fixed annual charge is not included.

For past months the PUN band average comes from the recorder's long-term
statistics of the PUN sensors (their value at the end of each month). Days
whose PUN is unknown get no cost, so the cost series may start later than the
consumption series.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
import logging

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
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter

from .const import DOMAIN, STATISTICS_BACKFILL_DAYS
from .pricing import (
    BANDS,
    COMPONENTS,
    PriceOptions,
    price_components,
    all_in_price,
    arera_band,
    energy_component,
    product_rates,
    to_float,
)

_LOGGER = logging.getLogger(__name__)


def statistic_ids(account_number: str) -> tuple[str, str]:
    """External statistic ids for an account (lowercase, [a-z0-9_] only)."""
    slug = "".join(c if c.isalnum() else "_" for c in account_number.lower())
    return (
        f"{DOMAIN}:{slug}_electricity_consumption",
        f"{DOMAIN}:{slug}_electricity_cost",
    )


async def _last_stat(hass: HomeAssistant, statistic_id: str) -> tuple[datetime | None, float]:
    """Start and running sum of the newest row of a statistic."""
    last = await get_instance(hass).async_add_executor_job(
        get_last_statistics, hass, 1, statistic_id, True, {"sum"}
    )
    rows = last.get(statistic_id) or []
    if not rows:
        return None, 0.0
    return dt_util.utc_from_timestamp(rows[0]["start"]), float(rows[0].get("sum") or 0.0)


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
    slug = "".join(c if c.isalnum() else "_" for c in account_number.lower())
    return f"{DOMAIN}:{slug}_cost_{key}"


def solar_savings_id(account_number: str) -> str:
    """External statistic id of the money saved by solar self-consumption."""
    slug = "".join(c if c.isalnum() else "_" for c in account_number.lower())
    return f"{DOMAIN}:{slug}_solar_savings"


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
        else dt_util.start_of_local_day(now.date() - timedelta(days=STATISTICS_BACKFILL_DAYS))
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
            energy_component(rates, band, pun.get((when.year, when.month), {}).get(band), options.losses_pct),
            options,
        )
        if price is None:
            if rows or last_start:
                break  # keep the running sum gap-free; retry from here next run
            continue  # before the first priced hour: the series starts later
        saved = kwh * price
        running += saved
        rows.append(StatisticData(start=when, state=round(saved, 4), sum=round(running, 4)))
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
    kwh_rows = [r for r in stats.get(consumption_id) or [] if r.get("change") is not None]
    if not cost_rows:
        return None

    days_in_month = (
        (month_start.replace(day=28) + timedelta(days=4)).replace(day=1) - month_start
    ).days
    days = len(cost_rows)
    last_day = dt_util.as_local(dt_util.utc_from_timestamp(cost_rows[-1]["start"])).date()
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
        return dt_util.as_local(last).date() + timedelta(days=1) if last else backfill_day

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
    days = [d for d in days if d["start"].date() >= start_day and d["end"].date() <= today]
    if not days:
        return 0

    rates = product_rates(account_data.get("current_electricity_product"))
    pun = (
        await _pun_by_month(hass, options, {(d["start"].year, d["start"].month) for d in days})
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
            month_pun = pun.get((start.year, start.month), {})
            totals = dict.fromkeys(COMPONENTS, 0.0)
            for band, kwh in (day["bands"] or {"F1": day["total"]}).items():
                per_kwh = price_components(rates, band, month_pun.get(band), options)
                if per_kwh is None:
                    totals = None
                    break
                for key in COMPONENTS:
                    totals[key] += kwh * per_kwh[key]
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
                    StatisticData(start=start, state=round(totals[key], 4), sum=round(part_sums[key], 4))
                )

        if not rates or (cost_last_start and start <= cost_last_start):
            continue
        month_pun = pun.get((start.year, start.month), {})
        bands = day["bands"] or {"F1": day["total"]}
        cost = 0.0
        for band, kwh in bands.items():
            price = all_in_price(
                energy_component(rates, band, month_pun.get(band), options.losses_pct),
                options,
            )
            if price is None:
                cost = None
                break
            cost += kwh * price
        if cost is None:
            if cost_rows or cost_last_start:
                # A gap in the middle would make the running sum wrong: stop
                # here and retry from this day on the next run
                rates = {}
            # Before the first priced day: the series simply starts later
            continue
        cost_sum += cost
        cost_rows.append(StatisticData(start=start, state=round(cost, 4), sum=round(cost_sum, 4)))

    names = {"energia": "energia (PUN e perdite)", "spread": "spread Octopus", "rete": "oneri di rete",
             "accise": "accise", "iva": "IVA"}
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
                unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
                unit_class=EnergyConverter.UNIT_CLASS,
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
