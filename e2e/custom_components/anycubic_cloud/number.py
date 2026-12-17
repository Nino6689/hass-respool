"""Spool weight numbers shaped like the real integration's."""

from __future__ import annotations

from homeassistant.components.number import NumberDeviceClass, NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfMass
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import DOMAIN, MAC, FakePrinter


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add a spool weight number per slot."""
    printer: FakePrinter = entry.runtime_data
    async_add_entities(SpoolWeight(printer, number) for number in printer.slots)


class SpoolWeight(NumberEntity):
    """The reel's start weight in grams."""

    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_native_min_value = 0
    _attr_native_max_value = 10000
    _attr_native_step = 1
    _attr_mode = NumberMode.BOX
    _attr_native_unit_of_measurement = UnitOfMass.GRAMS
    _attr_device_class = NumberDeviceClass.WEIGHT

    def __init__(self, printer: FakePrinter, number: int) -> None:
        self.printer = printer
        self.number = number
        key = f"ace_slot_{number}_spool_weight"
        self._attr_unique_id = f"{MAC}-{key}"
        self._attr_translation_key = key
        self._attr_name = f"ACE slot {number} spool weight"
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, f"{MAC}-ace-0")})

    @property
    def native_value(self) -> float:
        return self.printer.slots[self.number].spool_weight_g

    async def async_set_native_value(self, value: float) -> None:
        self.printer.slots[self.number].spool_weight_g = value
        self.printer.calls.append(
            {"action": "number.set_value", "slot": self.number, "value": value}
        )
        self.async_write_ha_state()
