"""Config flow for Octopus Energy Italy integration."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

from homeassistant import config_entries
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import voluptuous as vol

from .const import (
    CONF_EMAIL,
    CONF_EXCISE_EUR_KWH,
    CONF_IMPORT_STATISTICS,
    CONF_LOSSES_PCT,
    CONF_NETWORK_EUR_KWH,
    CONF_PASSWORD,
    CONF_PUN_BAND_ENTITY,
    CONF_PUN_F1_ENTITY,
    CONF_PUN_F2_ENTITY,
    CONF_PUN_F3_ENTITY,
    CONF_SELF_CONSUMPTION_ENTITY,
    CONF_VAT_PCT,
    DOMAIN,
)
from .octopus_energy_it import (
    OctopusEnergyIT,
    OctopusEnergyITAuthError,
    OctopusEnergyITConnectionError,
)
from .pricing import PriceOptions

_LOGGER = logging.getLogger(__name__)

_CREDENTIALS_SCHEMA = vol.Schema(
    {vol.Required(CONF_EMAIL): str, vol.Required(CONF_PASSWORD): str}
)


async def validate_credentials(
    hass: HomeAssistant, email: str, password: str
) -> tuple[bool, str | None, dict | None]:
    """Validate the credentials; return ``(valid, error_key, first_account)``."""
    octopus_api = OctopusEnergyIT(email, password, async_get_clientsession(hass))
    try:
        await octopus_api.authenticate()
        accounts = await octopus_api.fetch_accounts_with_initial_data()
    except OctopusEnergyITAuthError:
        return False, "invalid_auth", None
    except OctopusEnergyITConnectionError:
        return False, "cannot_connect", None
    except Exception:
        _LOGGER.exception("Unexpected error while validating credentials")
        return False, "unknown", None

    if not accounts:
        return False, "no_accounts", None
    return True, None, accounts[0]


def _unique_id(email: str) -> str:
    """Return the config entry unique ID for an Octopus login."""
    return email.strip().lower()


class OctopusEnergyITConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Octopus Energy Italy."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> OctopusEnergyITOptionsFlow:
        """Return the options flow (price and cost settings)."""
        return OctopusEnergyITOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            email = user_input[CONF_EMAIL].strip()
            await self.async_set_unique_id(_unique_id(email))
            self._abort_if_unique_id_configured()

            valid, error, account_data = await validate_credentials(
                self.hass, email, user_input[CONF_PASSWORD]
            )
            if valid:
                return self.async_create_entry(
                    title=f"Octopus Energy Italy ({email})",
                    data={
                        CONF_EMAIL: email,
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                        "account_data": account_data,
                    },
                )
            errors["base"] = error or "unknown"

        return self.async_show_form(
            step_id="user", data_schema=_CREDENTIALS_SCHEMA, errors=errors
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> config_entries.ConfigFlowResult:
        """Start reauthentication after the API rejected the stored credentials."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Ask for the new password of the configured account."""
        errors: dict[str, str] = {}
        entry = self._get_reauth_entry()
        email = entry.data[CONF_EMAIL]

        if user_input is not None:
            valid, error, _account = await validate_credentials(
                self.hass, email, user_input[CONF_PASSWORD]
            )
            if valid:
                return self.async_update_reload_and_abort(
                    entry,
                    data={**entry.data, CONF_PASSWORD: user_input[CONF_PASSWORD]},
                    reason="reauth_successful",
                )
            errors["base"] = error or "unknown"

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): str}),
            errors=errors,
            description_placeholders={"email": email},
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Change the credentials of an existing entry."""
        errors: dict[str, str] = {}
        entry = self._get_reconfigure_entry()
        current_email = entry.data.get(CONF_EMAIL, "")

        if user_input is not None:
            email = user_input[CONF_EMAIL].strip()
            await self.async_set_unique_id(_unique_id(email))
            # Entries created before unique IDs existed have none: allow them
            # to switch login; otherwise the email must stay the same account.
            if entry.unique_id is not None:
                self._abort_if_unique_id_mismatch(reason="wrong_account")

            valid, error, account_data = await validate_credentials(
                self.hass, email, user_input[CONF_PASSWORD]
            )
            if valid:
                return self.async_update_reload_and_abort(
                    entry,
                    data={
                        **entry.data,
                        CONF_EMAIL: email,
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                        "account_data": account_data,
                    },
                    title=f"Octopus Energy Italy ({email})",
                    reason="reconfigure_successful",
                )
            errors["base"] = error or "unknown"

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_EMAIL, default=current_email): str,
                    vol.Required(CONF_PASSWORD): str,
                }
            ),
            errors=errors,
            description_placeholders={"current_email": current_email},
        )


def _number(step: float | str, unit: str) -> selector.NumberSelector:
    """Return a box number selector; prices use step "any" (below 0.001)."""
    return selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=0,
            max=100,
            step=step,
            unit_of_measurement=unit,
            mode=selector.NumberSelectorMode.BOX,
        )
    )


class OctopusEnergyITOptionsFlow(config_entries.OptionsFlowWithReload):
    """Price and cost settings the API does not expose ("Prezzo e costi").

    Credentials are changed with the reconfigure flow, which leaves these
    options alone. Saving reloads the entry so the price sensor and the
    statistics import use the new values.
    """

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Open the price settings."""
        return await self.async_step_pricing(user_input)

    async def async_step_pricing(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Price components from the bill: band and PUN sensors, charges, VAT."""
        if user_input is not None:
            options = {**self.config_entry.options, **user_input}
            # An emptied optional selector is left out of user_input
            if CONF_SELF_CONSUMPTION_ENTITY not in user_input:
                options.pop(CONF_SELF_CONSUMPTION_ENTITY, None)
            return self.async_create_entry(title="", data=options)

        current = PriceOptions.from_entry(self.config_entry)
        sensor = selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor"))
        return self.async_show_form(
            step_id="pricing",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_PUN_BAND_ENTITY, default=current.band_entity
                    ): sensor,
                    vol.Required(
                        CONF_PUN_F1_ENTITY, default=current.pun_entities["F1"]
                    ): sensor,
                    vol.Required(
                        CONF_PUN_F2_ENTITY, default=current.pun_entities["F2"]
                    ): sensor,
                    vol.Required(
                        CONF_PUN_F3_ENTITY, default=current.pun_entities["F3"]
                    ): sensor,
                    vol.Required(CONF_LOSSES_PCT, default=current.losses_pct): _number(
                        0.1, "%"
                    ),
                    vol.Required(
                        CONF_NETWORK_EUR_KWH, default=current.network_eur_kwh
                    ): _number("any", "€/kWh"),
                    vol.Required(
                        CONF_EXCISE_EUR_KWH, default=current.excise_eur_kwh
                    ): _number("any", "€/kWh"),
                    vol.Required(CONF_VAT_PCT, default=current.vat_pct): _number(
                        1, "%"
                    ),
                    vol.Required(
                        CONF_IMPORT_STATISTICS, default=current.import_statistics
                    ): bool,
                    vol.Optional(
                        CONF_SELF_CONSUMPTION_ENTITY,
                        description={
                            "suggested_value": current.self_consumption_entity or None
                        },
                    ): selector.EntitySelector(
                        selector.EntitySelectorConfig(
                            domain="sensor", device_class="energy"
                        )
                    ),
                }
            ),
        )
