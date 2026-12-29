"""Config and options flow for ReSpool."""

from __future__ import annotations

from typing import Any

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentry,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.const import CONF_API_KEY, CONF_DEVICE_ID, CONF_URL, CONF_VERIFY_SSL
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.selector import (
    BooleanSelector,
    DeviceFilterSelectorConfig,
    DeviceSelector,
    DeviceSelectorConfig,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
import voluptuous as vol
from yarl import URL

from .adapters.base import device_label
from .adapters.octoprint import DOMAIN as OCTOPRINT_DOMAIN, OctoPrintError, async_read_job
from .const import (
    ADAPTER_CUSTOM,
    ADAPTER_KEYS,
    CONF_ADAPTER_PREFIX,
    CONF_ALLOW_WRITES,
    CONF_COLOR_ENTITY,
    CONF_LOADED_ENTITY,
    CONF_LOW_THRESHOLD,
    CONF_MATERIAL_ENTITY,
    CONF_NAME,
    CONF_PRINTING_ENTITY,
    CONF_REMAINING_ENTITY,
    CONF_REMAINING_UNIT,
    CONF_SPOOLMAN_URL,
    CONF_SPOOLMAN_USAGE,
    CONF_USED_ENTITY,
    CONF_USED_MEASURE,
    CONF_USED_MODE,
    CUSTOM_ENTITY_KEYS,
    DEFAULT_LOW_THRESHOLD,
    DOMAIN,
    MEASURE_LENGTH,
    MEASURE_MASS,
    MODE_CUMULATIVE,
    MODE_PER_PRINT,
    REMAINING_GRAMS,
    REMAINING_PERCENT,
    SUBENTRY_CUSTOM_SLOT,
    SUBENTRY_OCTOPRINT,
    spoolman_reads_usage,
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
        CONF_SPOOLMAN_USAGE: False,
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

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        """Custom slots and OctoPrint connections are added, edited and deleted as subentries."""
        return {SUBENTRY_CUSTOM_SLOT: CustomSlotFlow, SUBENTRY_OCTOPRINT: OctoPrintFlow}


class RespoolOptionsFlow(OptionsFlow):
    """Change the threshold, Spoolman URL, adapters and printer writes."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Show the options."""
        errors: dict[str, str] = {}
        current = default_options() | dict(self.config_entry.options)
        # An entry from before the option that had a Spoolman URL read usage
        # from Spoolman: show that. Any other entry starts with it off.
        if CONF_SPOOLMAN_USAGE not in self.config_entry.options:
            current[CONF_SPOOLMAN_USAGE] = spoolman_reads_usage(self.config_entry.options)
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
            vol.Required(CONF_SPOOLMAN_USAGE): BooleanSelector(),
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


NUMERIC_DOMAINS = ["sensor", "number", "input_number"]


def custom_slot_schema() -> vol.Schema:
    """Return the form for a custom slot."""

    def select(options: list[str], key: str) -> SelectSelector:
        return SelectSelector(
            SelectSelectorConfig(
                options=options, translation_key=key, mode=SelectSelectorMode.DROPDOWN
            )
        )

    return vol.Schema(
        {
            vol.Required(CONF_NAME): TextSelector(),
            vol.Optional(CONF_MATERIAL_ENTITY): EntitySelector(),
            vol.Optional(CONF_LOADED_ENTITY): EntitySelector(),
            vol.Optional(CONF_COLOR_ENTITY): EntitySelector(),
            vol.Optional(CONF_REMAINING_ENTITY): EntitySelector(
                EntitySelectorConfig(domain=NUMERIC_DOMAINS)
            ),
            vol.Required(CONF_REMAINING_UNIT, default=REMAINING_PERCENT): select(
                [REMAINING_PERCENT, REMAINING_GRAMS], CONF_REMAINING_UNIT
            ),
            vol.Optional(CONF_USED_ENTITY): EntitySelector(
                EntitySelectorConfig(domain=NUMERIC_DOMAINS)
            ),
            vol.Required(CONF_USED_MEASURE, default=MEASURE_MASS): select(
                [MEASURE_MASS, MEASURE_LENGTH], CONF_USED_MEASURE
            ),
            vol.Required(CONF_USED_MODE, default=MODE_CUMULATIVE): select(
                [MODE_CUMULATIVE, MODE_PER_PRINT], CONF_USED_MODE
            ),
            vol.Optional(CONF_PRINTING_ENTITY): EntitySelector(),
        }
    )


class CustomSlotFlow(ConfigSubentryFlow):
    """Describe a slot of any printer with entities (add and edit)."""

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """Add a custom slot."""
        return await self._form("user", user_input, None)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Edit a custom slot."""
        return await self._form("reconfigure", user_input, self._get_reconfigure_subentry())

    async def _form(
        self, step_id: str, user_input: dict[str, Any] | None, subentry: ConfigSubentry | None
    ) -> SubentryFlowResult:
        errors: dict[str, str] = {}
        placeholders = {"adapter": ""}
        if user_input is not None:
            data = self._validate(user_input, subentry, errors, placeholders)
            if not errors:
                entry = self._get_entry()
                if subentry is None:
                    return self.async_create_entry(title=data[CONF_NAME], data=data)
                return self.async_update_and_abort(
                    entry, subentry, title=data[CONF_NAME], data=data
                )
            suggested = user_input
        else:
            suggested = self._shown(subentry.data) if subentry else {}
        return self.async_show_form(
            step_id=step_id,
            data_schema=self.add_suggested_values_to_schema(custom_slot_schema(), suggested),
            errors=errors,
            description_placeholders=placeholders,
        )

    def _shown(self, data: Any) -> dict[str, Any]:
        """Return stored settings with registry ids turned back into entity ids."""
        ent_reg = er.async_get(self.hass)
        shown = dict(data)
        for key in CUSTOM_ENTITY_KEYS:
            if shown.get(key):
                shown[key] = er.async_resolve_entity_id(ent_reg, shown[key]) or shown[key]
        return shown

    def _validate(
        self,
        user_input: dict[str, Any],
        subentry: ConfigSubentry | None,
        errors: dict[str, str],
        placeholders: dict[str, str],
    ) -> dict[str, Any]:
        ent_reg = er.async_get(self.hass)
        dev_reg = dr.async_get(self.hass)
        name = str(user_input.get(CONF_NAME) or "").strip()
        if not name:
            errors[CONF_NAME] = "name_required"
        data: dict[str, Any] = {
            CONF_NAME: name,
            CONF_REMAINING_UNIT: user_input[CONF_REMAINING_UNIT],
            CONF_USED_MEASURE: user_input[CONF_USED_MEASURE],
            CONF_USED_MODE: user_input[CONF_USED_MODE],
        }
        entry = self._get_entry()
        custom = (
            entry.runtime_data.adapters.get(ADAPTER_CUSTOM)
            if entry.state is ConfigEntryState.LOADED
            else None
        )
        for key in CUSTOM_ENTITY_KEYS:
            entity_id = user_input.get(key)
            if not entity_id:
                continue
            registered = ent_reg.async_get(entity_id)
            if registered is not None and custom is not None:
                device = dev_reg.async_get(registered.device_id) if registered.device_id else None
                if (other := custom.claimed_elsewhere(registered, device)) is not None:
                    errors[key] = "entity_claimed"
                    placeholders["adapter"] = other.name
            # Stored by registry id, so renaming the entity keeps the slot working.
            data[key] = registered.id if registered is not None else entity_id
        if not any(data.get(key) for key in CUSTOM_ENTITY_KEYS):
            errors["base"] = "no_entities"
        if used := data.get(CONF_USED_ENTITY):
            for other_id, other in entry.subentries.items():
                if (
                    other.subentry_type == SUBENTRY_CUSTOM_SLOT
                    and (subentry is None or other_id != subentry.subentry_id)
                    and other.data.get(CONF_USED_ENTITY) == used
                ):
                    errors[CONF_USED_ENTITY] = "used_in_another_slot"
        return data


def octoprint_schema(*, new: bool) -> vol.Schema:
    """Return the form for an OctoPrint connection; an edit may leave the key out."""
    key = vol.Required(CONF_API_KEY) if new else vol.Optional(CONF_API_KEY)
    return vol.Schema(
        {
            vol.Required(CONF_DEVICE_ID): DeviceSelector(
                DeviceSelectorConfig(
                    filter=DeviceFilterSelectorConfig(integration=OCTOPRINT_DOMAIN)
                )
            ),
            vol.Required(CONF_URL): URL_SELECTOR,
            key: TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
            vol.Required(CONF_VERIFY_SSL, default=True): BooleanSelector(),
        }
    )


class OctoPrintFlow(ConfigSubentryFlow):
    """Give ReSpool an address and API key of its own for an OctoPrint printer."""

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> SubentryFlowResult:
        """Connect a printer."""
        if not self.hass.config_entries.async_entries(OCTOPRINT_DOMAIN):
            return self.async_abort(reason="no_octoprint")
        return await self._form("user", user_input, None)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        """Edit a connection."""
        return await self._form("reconfigure", user_input, self._get_reconfigure_subentry())

    async def _form(
        self, step_id: str, user_input: dict[str, Any] | None, subentry: ConfigSubentry | None
    ) -> SubentryFlowResult:
        errors: dict[str, str] = {}
        # The stored key is never sent back to the form.
        stored = {k: v for k, v in subentry.data.items() if k != CONF_API_KEY} if subentry else {}
        if user_input is not None:
            data = await self._validate(user_input, subentry, errors)
            if not errors:
                device = dr.async_get(self.hass).async_get(data[CONF_DEVICE_ID])
                title = device_label(device) or "OctoPrint"
                if subentry is None:
                    return self.async_create_entry(title=title, data=data)
                return self.async_update_and_abort(
                    self._get_entry(), subentry, title=title, data=data
                )
        return self.async_show_form(
            step_id=step_id,
            data_schema=self.add_suggested_values_to_schema(
                octoprint_schema(new=subentry is None), stored if user_input is None else user_input
            ),
            errors=errors,
        )

    def _connected(self, device_id: str, subentry: ConfigSubentry | None) -> bool:
        """Return True when another connection is for this printer."""
        return any(
            other.subentry_type == SUBENTRY_OCTOPRINT
            and (subentry is None or other_id != subentry.subentry_id)
            and other.data[CONF_DEVICE_ID] == device_id
            for other_id, other in self._get_entry().subentries.items()
        )

    async def _validate(
        self, user_input: dict[str, Any], subentry: ConfigSubentry | None, errors: dict[str, str]
    ) -> dict[str, Any]:
        """Return the tidied connection after trying it."""
        data = user_input | {CONF_API_KEY: user_input.get(CONF_API_KEY, "").strip()}
        try:
            data[CONF_URL] = normalise_url(data[CONF_URL])
            origin = URL(data[CONF_URL]).origin()
        except ValueError:
            errors[CONF_URL] = "invalid_url"
            return data
        if not data[CONF_API_KEY]:
            # Left empty, the stored key stays, but it only ever goes to the
            # server it was given for.
            if subentry is None or URL(subentry.data[CONF_URL]).origin() != origin:
                errors[CONF_API_KEY] = "key_needed"
            else:
                data[CONF_API_KEY] = subentry.data[CONF_API_KEY]
        if self._connected(data[CONF_DEVICE_ID], subentry):
            errors[CONF_DEVICE_ID] = "already_connected"
        if errors:
            return data
        try:
            await async_read_job(self.hass, data)
        except OctoPrintError as err:
            errors[CONF_API_KEY if err.reason == "invalid_auth" else CONF_URL] = err.reason
        # Another form may have been saved while OctoPrint was answering.
        if self._connected(data[CONF_DEVICE_ID], subentry):
            errors[CONF_DEVICE_ID] = "already_connected"
        return data
