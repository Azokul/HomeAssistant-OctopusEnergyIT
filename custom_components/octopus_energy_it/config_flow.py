"""Config flow for Octopus Energy Italy integration."""

import logging

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.helpers import selector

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
from .octopus_energy_it import OctopusEnergyIT
from .pricing import PriceOptions

_LOGGER = logging.getLogger(__name__)


async def validate_credentials(
    hass: HomeAssistant, email: str, password: str
) -> tuple[bool, str | None, dict | None]:
    """Validate the user credentials by attempting API login."""
    octopus_api = OctopusEnergyIT(email, password)
    try:
        login_success = await octopus_api.login()

        if not login_success:
            return False, "invalid_auth", None

        # Get the first account if login is successful
        accounts = await octopus_api.fetch_accounts_with_initial_data()

        if not accounts:
            return False, "no_accounts", None

        # Return the complete first account data instead of just the number
        account_data = accounts[0]
        return True, None, account_data
    except Exception:
        _LOGGER.exception("Unexpected error while validating credentials")
        return False, "unknown", None


class OctopusEnergyITConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Octopus Energy Italy."""

    VERSION = 1

    @staticmethod
    def async_get_options_flow(config_entry):
        """Get the options flow for this handler."""
        return OctopusEnergyITOptionsFlow()

    async def async_step_user(self, user_input: dict | None = None):
        """Handle the initial step."""
        errors = {}

        if user_input is not None:
            email = user_input[CONF_EMAIL]
            password = user_input[CONF_PASSWORD]

            valid, error, account_data = await validate_credentials(
                self.hass, email, password
            )

            if valid:
                # Store the complete account data in user_input
                user_input["account_data"] = account_data
                return self.async_create_entry(
                    title=f"Octopus Energy Italy ({email})", data=user_input
                )

            if error:
                errors["base"] = error

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_EMAIL): str,
                    vol.Required(CONF_PASSWORD): str,
                }
            ),
            errors=errors,
        )

    async def async_step_reconfigure(self, user_input: dict | None = None):
        """Handle reconfiguration of the integration."""
        errors = {}

        # Get the entry from the context
        entry_id = self.context.get("entry_id")
        if not entry_id:
            return self.async_abort(reason="reconfigure_failed")
        reconfigure_entry = self.hass.config_entries.async_get_entry(entry_id)
        if reconfigure_entry is None:
            return self.async_abort(reason="reconfigure_failed")

        if user_input is not None:
            email = user_input[CONF_EMAIL]
            password = user_input[CONF_PASSWORD]

            # Validate the new credentials
            valid, error, account_data = await validate_credentials(
                self.hass, email, password
            )

            if valid:
                # Update the config entry with new credentials
                new_data = {
                    **reconfigure_entry.data,
                    CONF_EMAIL: email,
                    CONF_PASSWORD: password,
                }
                if account_data:
                    new_data["account_data"] = account_data

                return self.async_update_reload_and_abort(
                    reconfigure_entry,
                    data=new_data,
                    title=f"Octopus Energy Italy ({email})",
                    reason="reconfigure_successful",
                )

            if error:
                errors["base"] = error

        # Pre-populate with current credentials
        current_email = reconfigure_entry.data.get(CONF_EMAIL, "")

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_EMAIL, default=current_email): str,
                    vol.Required(CONF_PASSWORD): str,
                }
            ),
            errors=errors,
            description_placeholders={
                "current_email": current_email,
            },
        )


class OctopusEnergyITOptionsFlow(config_entries.OptionsFlow):
    """Handle an options flow for Octopus Energy Italy."""

    async def async_step_init(self, user_input: dict | None = None):
        """Choose what to change."""
        return self.async_show_menu(step_id="init", menu_options=["pricing", "credentials"])

    async def async_step_pricing(self, user_input: dict | None = None):
        """Price components that the API does not expose (from the bill)."""
        if user_input is not None:
            return self.async_create_entry(
                title="", data={**self.config_entry.options, **user_input}
            )

        current = PriceOptions.from_entry(self.config_entry)
        sensor = selector.EntitySelector(selector.EntitySelectorConfig(domain="sensor"))

        # NumberSelector refuses steps below 0.001, so prices take "any"
        def number(step: float | str, unit: str) -> selector.NumberSelector:
            return selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0, max=100, step=step, unit_of_measurement=unit,
                    mode=selector.NumberSelectorMode.BOX,
                )
            )

        return self.async_show_form(
            step_id="pricing",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_PUN_BAND_ENTITY, default=current.band_entity): sensor,
                    vol.Required(CONF_PUN_F1_ENTITY, default=current.pun_entities["F1"]): sensor,
                    vol.Required(CONF_PUN_F2_ENTITY, default=current.pun_entities["F2"]): sensor,
                    vol.Required(CONF_PUN_F3_ENTITY, default=current.pun_entities["F3"]): sensor,
                    vol.Required(CONF_LOSSES_PCT, default=current.losses_pct): number(0.1, "%"),
                    vol.Required(CONF_NETWORK_EUR_KWH, default=current.network_eur_kwh): number("any", "€/kWh"),
                    vol.Required(CONF_EXCISE_EUR_KWH, default=current.excise_eur_kwh): number("any", "€/kWh"),
                    vol.Required(CONF_VAT_PCT, default=current.vat_pct): number(1, "%"),
                    vol.Required(CONF_IMPORT_STATISTICS, default=current.import_statistics): bool,
                    vol.Optional(
                        CONF_SELF_CONSUMPTION_ENTITY,
                        description={"suggested_value": current.self_consumption_entity or None},
                    ): selector.EntitySelector(
                        selector.EntitySelectorConfig(domain="sensor", device_class="energy")
                    ),
                }
            ),
        )

    async def async_step_credentials(self, user_input: dict | None = None):
        """Update the e-mail and password."""
        errors = {}

        if user_input is not None:
            email = user_input[CONF_EMAIL]
            password = user_input[CONF_PASSWORD]

            # Validate the new credentials
            valid, error, account_data = await validate_credentials(
                self.hass, email, password
            )

            if valid:
                # Update the config entry with new credentials
                new_data = {
                    **self.config_entry.data,
                    CONF_EMAIL: email,
                    CONF_PASSWORD: password,
                }
                if account_data:
                    new_data["account_data"] = account_data

                # Update the entry
                self.hass.config_entries.async_update_entry(
                    self.config_entry,
                    data=new_data,
                    title=f"Octopus Energy Italy ({email})",
                )

                # Credentials live in data; keep the price options as they are
                return self.async_create_entry(
                    title="", data=dict(self.config_entry.options)
                )

            if error:
                errors["base"] = error

        # Pre-populate with current credentials
        current_email = self.config_entry.data.get(CONF_EMAIL, "")

        return self.async_show_form(
            step_id="credentials",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_EMAIL, default=current_email): str,
                    vol.Required(CONF_PASSWORD): str,
                }
            ),
            errors=errors,
        )
