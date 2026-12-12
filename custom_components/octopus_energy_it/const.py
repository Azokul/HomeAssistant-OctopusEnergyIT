"""Constants for the Octopus Energy Italy integration."""

DOMAIN = "octopus_energy_it"

CONF_EMAIL = "email"
CONF_PASSWORD = "password"  # nosec B105 — config key name, not a hardcoded credential

# Intelligent Octopus discount on the energy price of smart charges, in %.
# Kept in the entry options and set with a number entity; the API does not
# expose it (30 % in the July 2026 rules).
CONF_SMART_CHARGING_DISCOUNT = "smart_charging_discount"
DEFAULT_SMART_CHARGING_DISCOUNT = 30

# Fast polling cycle (devices and planned dispatches); the account, tariffs
# and readings are refreshed less often, see octopus_energy_it.py.
UPDATE_INTERVAL = 30  # seconds

# Price options (options flow, "Prezzo e costi"). The current price is
# (PUN of the current band x (1 + losses) + Octopus spread + network/system
# charges + excise) x (1 + VAT); fixed-price products use their F1/F2/F3 rates
# instead of PUN + spread.
CONF_PUN_BAND_ENTITY = "pun_band_entity"  # enum sensor: F1 / F2 / F3
CONF_PUN_F1_ENTITY = "pun_f1_entity"
CONF_PUN_F2_ENTITY = "pun_f2_entity"
CONF_PUN_F3_ENTITY = "pun_f3_entity"
CONF_LOSSES_PCT = "losses_pct"
CONF_NETWORK_EUR_KWH = "network_eur_kwh"
CONF_EXCISE_EUR_KWH = "excise_eur_kwh"
CONF_VAT_PCT = "vat_pct"
CONF_IMPORT_STATISTICS = "import_statistics"
# Optional energy sensor of solar self-consumption (kWh, total/total_increasing):
# its hourly statistics, priced at the band of each hour, give the money saved
CONF_SELF_CONSUMPTION_ENTITY = "self_consumption_entity"

# Defaults match the PUN sensor integration (virtualdj/pun_sensor) and ARERA
# values for a domestic resident supply (losses 10.2 %, VAT 10 %).
DEFAULT_PUN_BAND_ENTITY = "sensor.pun_fascia_corrente"
DEFAULT_PUN_F1_ENTITY = "sensor.pun_fascia_f1"
DEFAULT_PUN_F2_ENTITY = "sensor.pun_fascia_f2"
DEFAULT_PUN_F3_ENTITY = "sensor.pun_fascia_f3"
DEFAULT_LOSSES_PCT = 10.2
DEFAULT_NETWORK_EUR_KWH = 0.0
DEFAULT_EXCISE_EUR_KWH = 0.0227
DEFAULT_VAT_PCT = 10.0

# Daily consumption by band (F1/F2/F3) is imported as long-term statistics
STATISTICS_IMPORT_INTERVAL_HOURS = 3
STATISTICS_BACKFILL_DAYS = 400
# Dispatcher signal (format with the entry_id) after a new month summary
SIGNAL_MONTH_SUMMARY = DOMAIN + "_month_summary_{}"

# Token management
TOKEN_REFRESH_MARGIN = (
    300  # Refresh token if less than 300 seconds (5 minutes) remaining
)
TOKEN_AUTO_REFRESH_INTERVAL = 50 * 60  # Auto refresh token every 50 minutes

# Login retry settings
LOGIN_RETRIES = 5
LOGIN_INITIAL_DELAY = 1  # seconds
LOGIN_MAX_DELAY = 30  # seconds

# Debug options
DEBUG_ENABLED = False
LOG_API_RESPONSES = False  # Set to True to log full API responses
LOG_TOKEN_RESPONSES = (
    False  # Set to True to log token-related responses (login, refresh)
)
