"""Config and options flow for ReSpool."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
import voluptuous as vol

from .const import (
    ADAPTER_KEYS,
    CONF_ADAPTER_PREFIX,
    CONF_ALLOW_WRITES,
    CONF_LOW_THRESHOLD,
    CONF_SPOOLMAN_URL,
    DEFAULT_LOW_THRESHOLD,
    DOMAIN,
)
from .spoolman import NotSpoolman, SpoolmanError, async_validate_spoolman, normalise_url

THRESHOLD_SELECTOR = NumberSelector(
    NumberSelectorConfig(
        min=1, max=90, step=1, mode=NumberSelectorMode.BOX, unit_of_measurement="%"
    )
)
URL_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.URL))


async def check_spoolman(hass: HomeAssistant, url: str | None) -> tuple[str | None, str | None]:
    """Return (normalised url, error key). An empty url disables the mirror."""
    if not url or not url.strip():
        return None, None
    try:
        cleaned = normalise_url(url)
    except ValueError:
        return None, "invalid_url"
    try:
        await async_validate_spoolman(hass, cleaned)
    except NotSpoolman:
        return None, "not_spoolman"
    except SpoolmanError as err:
        return None, "not_spoolman" if err.status == 404 else "cannot_connect"
    return cleaned, None


def default_options() -> dict[str, Any]:
    """Return the options a new entry starts with."""
    return {
        CONF_LOW_THRESHOLD: DEFAULT_LOW_THRESHOLD,
        CONF_SPOOLMAN_URL: None,
        CONF_ALLOW_WRITES: True,
        **{f"{CONF_ADAPTER_PREFIX}{key}": True for key in ADAPTER_KEYS},
    }


class RespoolConfigFlow(ConfigFlow, domain=DOMAIN):
    """Set up ReSpool (one instance)."""

    VERSION = 1
    MINOR_VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Ask for the threshold and an optional Spoolman URL."""
        errors: dict[str, str] = {}
        if user_input is not None:
            url, error = await check_spoolman(self.hass, user_input.get(CONF_SPOOLMAN_URL))
            if error:
                errors[CONF_SPOOLMAN_URL] = error
            else:
                options = default_options() | {
                    CONF_LOW_THRESHOLD: int(user_input[CONF_LOW_THRESHOLD]),
                    CONF_SPOOLMAN_URL: url,
                }
                return self.async_create_entry(title="ReSpool", data={}, options=options)
        schema = vol.Schema(
            {
                vol.Required(CONF_LOW_THRESHOLD, default=DEFAULT_LOW_THRESHOLD): THRESHOLD_SELECTOR,
                vol.Optional(CONF_SPOOLMAN_URL): URL_SELECTOR,
            }
        )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(schema, user_input or {}),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> RespoolOptionsFlow:
        """Return the options flow."""
        return RespoolOptionsFlow()


class RespoolOptionsFlow(OptionsFlow):
    """Change the threshold, Spoolman URL, adapters and printer writes."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show the options."""
        errors: dict[str, str] = {}
        current = default_options() | dict(self.config_entry.options)
        if user_input is not None:
            url, error = await check_spoolman(self.hass, user_input.get(CONF_SPOOLMAN_URL))
            if error:
                errors[CONF_SPOOLMAN_URL] = error
            else:
                options = current | user_input
                options[CONF_LOW_THRESHOLD] = int(user_input[CONF_LOW_THRESHOLD])
                options[CONF_SPOOLMAN_URL] = url
                return self.async_create_entry(data=options)
        fields: dict[Any, Any] = {
            vol.Required(CONF_LOW_THRESHOLD): THRESHOLD_SELECTOR,
            vol.Optional(CONF_SPOOLMAN_URL): URL_SELECTOR,
            vol.Required(CONF_ALLOW_WRITES): BooleanSelector(),
        }
        for key in ADAPTER_KEYS:
            fields[vol.Required(f"{CONF_ADAPTER_PREFIX}{key}")] = BooleanSelector()
        suggested = {k: v for k, v in current.items() if v is not None}
        if user_input is not None:
            suggested |= user_input
        return self.async_show_form(
            step_id="init",
            data_schema=self.add_suggested_values_to_schema(vol.Schema(fields), suggested),
            errors=errors,
        )
