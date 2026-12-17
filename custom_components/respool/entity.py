"""Base entities: one device per spool, plus a totals device."""

from __future__ import annotations

from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity

from .const import DOMAIN
from .manager import RespoolManager, totals_identifier
from .models import SpoolEntry


class SpoolEntity(Entity):
    """An entity of one spool's device."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, manager: RespoolManager, spool_id: str, key: str) -> None:
        """Initialise the entity."""
        self._manager = manager
        self._spool_id = spool_id
        self._attr_unique_id = f"{spool_id}_{key}"
        self._attr_translation_key = key
        spool = manager.registry.spools[spool_id]
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, spool_id)},
            name=spool.display_name,
            model=spool.model,
        )

    @property
    def spool(self) -> SpoolEntry | None:
        """Return the spool, if it still exists."""
        return self._manager.registry.spools.get(self._spool_id)

    @property
    def available(self) -> bool:
        """Return True while the spool exists."""
        return self.spool is not None

    async def async_added_to_hass(self) -> None:
        """Follow the spool."""
        self.async_on_remove(self._manager.registry.async_add_listener(self._spool_changed))

    @callback
    def _spool_changed(self, kind: str, spool_id: str) -> None:
        if spool_id == self._spool_id and kind == "updated":
            self.async_write_ha_state()


class TotalsEntity(Entity):
    """An entity of the ReSpool totals device."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, manager: RespoolManager, key: str) -> None:
        """Initialise the entity."""
        self._manager = manager
        entry_id = manager.entry.entry_id
        self._attr_unique_id = f"{entry_id}_{key}"
        self._attr_translation_key = key
        self._attr_device_info = DeviceInfo(
            identifiers={totals_identifier(entry_id)},
            name="ReSpool",
            manufacturer="ReSpool",
            model="Spool registry",
            sw_version=manager.version,
        )

    async def async_added_to_hass(self) -> None:
        """Follow every spool."""
        self.async_on_remove(self._manager.registry.async_add_listener(self._changed))

    @callback
    def _changed(self, kind: str, spool_id: str) -> None:
        self.async_write_ha_state()
