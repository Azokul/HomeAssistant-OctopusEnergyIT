"""All-in electricity price for the current ARERA band (F1/F2/F3).

Variable products (e.g. Octopus Flex) charge the PUN of the band plus a fixed
spread, which the API exposes as the product's consumption charge. Fixed
products charge their own F1/F2/F3 rates. On top of either come network and
system charges, excise and VAT, which the API does not expose: they are set in
the integration options (values from the bill).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from homeassistant.config_entries import ConfigEntry

from .const import (
    CONF_EXCISE_EUR_KWH,
    CONF_IMPORT_STATISTICS,
    CONF_LOSSES_PCT,
    CONF_NETWORK_EUR_KWH,
    CONF_PUN_BAND_ENTITY,
    CONF_PUN_F1_ENTITY,
    CONF_PUN_F2_ENTITY,
    CONF_PUN_F3_ENTITY,
    CONF_SELF_CONSUMPTION_ENTITY,
    CONF_VAT_PCT,
    DEFAULT_EXCISE_EUR_KWH,
    DEFAULT_LOSSES_PCT,
    DEFAULT_NETWORK_EUR_KWH,
    DEFAULT_PUN_BAND_ENTITY,
    DEFAULT_PUN_F1_ENTITY,
    DEFAULT_PUN_F2_ENTITY,
    DEFAULT_PUN_F3_ENTITY,
    DEFAULT_VAT_PCT,
)

BANDS = ("F1", "F2", "F3")


@dataclass(frozen=True)
class PriceOptions:
    """Price settings from the config entry options."""

    band_entity: str
    pun_entities: dict[str, str]
    losses_pct: float
    network_eur_kwh: float
    excise_eur_kwh: float
    vat_pct: float
    import_statistics: bool
    self_consumption_entity: str

    @classmethod
    def from_entry(cls, entry: ConfigEntry) -> PriceOptions:
        opts = entry.options
        return cls(
            band_entity=opts.get(CONF_PUN_BAND_ENTITY, DEFAULT_PUN_BAND_ENTITY),
            pun_entities={
                "F1": opts.get(CONF_PUN_F1_ENTITY, DEFAULT_PUN_F1_ENTITY),
                "F2": opts.get(CONF_PUN_F2_ENTITY, DEFAULT_PUN_F2_ENTITY),
                "F3": opts.get(CONF_PUN_F3_ENTITY, DEFAULT_PUN_F3_ENTITY),
            },
            losses_pct=float(opts.get(CONF_LOSSES_PCT, DEFAULT_LOSSES_PCT)),
            network_eur_kwh=float(
                opts.get(CONF_NETWORK_EUR_KWH, DEFAULT_NETWORK_EUR_KWH)
            ),
            excise_eur_kwh=float(opts.get(CONF_EXCISE_EUR_KWH, DEFAULT_EXCISE_EUR_KWH)),
            vat_pct=float(opts.get(CONF_VAT_PCT, DEFAULT_VAT_PCT)),
            import_statistics=bool(opts.get(CONF_IMPORT_STATISTICS, True)),
            self_consumption_entity=opts.get(CONF_SELF_CONSUMPTION_ENTITY) or "",
        )


def _easter(year: int) -> date:
    """Gregorian Easter Sunday (anonymous algorithm)."""
    a, b, c = year % 19, year // 100, year % 100
    d, e = b // 4, b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i, k = c // 4, c % 4
    weekday_shift = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * weekday_shift) // 451
    month = (h + weekday_shift - 7 * m + 114) // 31
    day = (h + weekday_shift - 7 * m + 114) % 31 + 1
    return date(year, month, day)


def italian_holidays(year: int) -> set[date]:
    """National holidays that ARERA bills entirely in F3."""
    fixed = [
        (1, 1),
        (1, 6),
        (4, 25),
        (5, 1),
        (6, 2),
        (8, 15),
        (11, 1),
        (12, 8),
        (12, 25),
        (12, 26),
    ]
    days = {date(year, m, d) for m, d in fixed}
    days.add(_easter(year) + timedelta(days=1))  # Easter Monday
    return days


def arera_band(when: datetime) -> str:
    """Return the ARERA band of a local time.

    F1 weekdays 8-19, F2 weekdays 7-8 and 19-23 plus Saturdays 7-23, F3
    nights, Sundays and national holidays.
    """
    day = when.date()
    hour = when.hour
    if when.weekday() == 6 or day in italian_holidays(day.year):
        return "F3"
    if hour < 7 or hour >= 23:
        return "F3"
    if when.weekday() == 5:
        return "F2"
    return "F1" if 8 <= hour < 19 else "F2"


def to_float(value) -> float | None:
    """Parse API or state values ("0,0133", "0.0133", Decimal strings)."""
    if value is None:
        return None
    try:
        return float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return None


def product_rates(product: dict | None) -> dict:
    """Return the product's type and per-band rates from the coordinator data.

    For a variable product the rates are the spread added to the PUN; for a
    fixed product they are the full energy price of each band (F2/F3 fall back
    to F1 on single-rate products).
    """
    if not product:
        return {}
    pricing = product.get("pricing") or {}
    base = to_float(pricing.get("base"))
    if base is None:
        return {}
    # "productType" is FIXED / VARIABLE; "type" is only Simple / TimeOfUse
    product_type = (product.get("productType") or "").upper()
    return {
        "variable": product_type == "VARIABLE",
        "F1": base,
        "F2": to_float(pricing.get("f2")) or base,
        "F3": to_float(pricing.get("f3")) or base,
    }


def energy_component(
    rates: dict, band: str, pun: float | None, losses_pct: float
) -> float | None:
    """€/kWh of energy before charges and taxes, for one band."""
    rate = rates.get(band)
    if rate is None:
        return None
    if not rates.get("variable"):
        return rate
    if pun is None:
        return None
    return pun * (1 + losses_pct / 100) + rate


# Parts of the all-in price, bottom to top as the charts stack them
COMPONENTS = ("energia", "spread", "rete", "accise", "iva")


def price_components(
    rates: dict, band: str, pun: float | None, options: PriceOptions
) -> dict[str, float] | None:
    """€/kWh of each part of the price; they add up to all_in_price().

    energia: PUN with grid losses (variable) or the band rate (fixed);
    spread: Octopus' margin on variable products; rete: network and system
    charges; accise: excise; iva: VAT on all of the above.
    """
    rate = rates.get(band)
    if rate is None:
        return None
    if rates.get("variable"):
        if pun is None:
            return None
        parts = {"energia": pun * (1 + options.losses_pct / 100), "spread": rate}
    else:
        parts = {"energia": rate, "spread": 0.0}
    parts["rete"] = options.network_eur_kwh
    parts["accise"] = options.excise_eur_kwh
    parts["iva"] = sum(parts.values()) * options.vat_pct / 100
    return parts


def all_in_price(energy: float | None, options: PriceOptions) -> float | None:
    """Energy component plus network/system charges and excise, with VAT."""
    if energy is None:
        return None
    return (energy + options.network_eur_kwh + options.excise_eur_kwh) * (
        1 + options.vat_pct / 100
    )
