"""ReSpool: one spool registry for every printer in Home Assistant."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN
from .manager import RespoolManager
from .services import async_setup_services
from .websocket import async_setup_websocket

PLATFORMS: list[Platform] = [Platform.BINARY_SENSOR, Platform.SENSOR, Platform.TODO]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

type RespoolConfigEntry = ConfigEntry[RespoolManager]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the WebSocket commands and actions once."""
    async_setup_websocket(hass)
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: RespoolConfigEntry) -> bool:
    """Set up ReSpool from a config entry."""
    manager = RespoolManager(hass, entry)
    await manager.async_setup()
    entry.runtime_data = manager
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    return True


async def _async_options_updated(hass: HomeAssistant, entry: RespoolConfigEntry) -> None:
    """Reload when the options change."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: RespoolConfigEntry) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_unload()
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: RespoolConfigEntry) -> None:
    """Delete the stored registry when the integration is removed."""
    from .registry import SpoolRegistry

    await SpoolRegistry(hass, 0).async_remove_store()


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: RespoolConfigEntry, device: dr.DeviceEntry
) -> bool:
    """Deleting a spool's device from the UI deletes the spool."""
    manager = entry.runtime_data
    for domain, identifier in device.identifiers:
        if domain != DOMAIN:
            continue
        if identifier.endswith("_totals"):
            return False
        if identifier in manager.registry.spools:
            # Home Assistant removes the device itself after this returns.
            manager.devices_removed_by_ha.add(identifier)
            results = await manager.async_apply(
                [{"type": "delete", "id": identifier}], remember=False
            )
            return bool(results[0]["ok"])
    return True
