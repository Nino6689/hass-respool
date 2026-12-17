"""Running-low binary sensor per spool."""

from __future__ import annotations

from typing import TYPE_CHECKING

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .entity import SpoolEntity
from .manager import RespoolManager

if TYPE_CHECKING:
    from . import RespoolConfigEntry

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: RespoolConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up running-low sensors as spools appear."""
    manager = entry.runtime_data
    known: set[str] = set()

    @callback
    def add(spool_ids: list[str]) -> None:
        new = [s for s in spool_ids if s not in known and s in manager.registry.spools]
        known.update(new)
        async_add_entities(RunningLowSensor(manager, spool_id) for spool_id in new)

    @callback
    def changed(kind: str, spool_id: str) -> None:
        if kind == "added":
            add([spool_id])
        elif kind == "removed":
            known.discard(spool_id)

    add(list(manager.registry.spools))
    entry.async_on_unload(manager.registry.async_add_listener(changed))


class RunningLowSensor(SpoolEntity, BinarySensorEntity):
    """On when the spool is at or below the running-low threshold."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, manager: RespoolManager, spool_id: str) -> None:
        """Initialise the sensor."""
        super().__init__(manager, spool_id, "running_low")

    @property
    def is_on(self) -> bool | None:
        """Return True when running low."""
        spool = self.spool
        if spool is None:
            return None
        return spool.is_running_low(self._manager.registry.threshold_pct)
