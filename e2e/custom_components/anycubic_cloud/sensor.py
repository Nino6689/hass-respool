"""ACE slot sensors shaped like the real integration's."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfMass
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import DOMAIN, MAC, SIGNAL, FakePrinter


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Add a slot sensor and a filament_used sensor per slot."""
    printer: FakePrinter = entry.runtime_data
    entities: list[SensorEntity] = []
    for number in printer.slots:
        entities.append(AceSlotSensor(printer, number))
        entities.append(FilamentUsedSensor(printer, number))
    async_add_entities(entities)


class _Base(SensorEntity):
    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, printer: FakePrinter, number: int, key: str, name: str) -> None:
        self.printer = printer
        self.number = number
        self._attr_unique_id = f"{MAC}-{key}"
        self._attr_translation_key = key
        self._attr_name = name
        self._attr_device_info = DeviceInfo(identifiers={(DOMAIN, f"{MAC}-ace-0")})

    async def async_added_to_hass(self) -> None:
        self.async_on_remove(async_dispatcher_connect(self.hass, SIGNAL, self.async_write_ha_state))


class AceSlotSensor(_Base):
    """State = material; attributes like the real `ace_slot_N`."""

    def __init__(self, printer: FakePrinter, number: int) -> None:
        super().__init__(printer, number, f"ace_slot_{number}", f"ACE Slot {number}")

    @property
    def native_value(self) -> str | None:
        return self.printer.slots[self.number].material

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        slot = self.printer.slots[self.number]
        return {
            "slot": self.number,
            "color_hex": slot.color_hex,
            "colors_hex": [slot.color_hex] if slot.color_hex else [],
            "is_multi_color": False,
            "sku": slot.sku,
            "status": 5 if slot.loaded else 0,
            "spool_loaded": slot.loaded,
            "consumables_percent": None,
        }


class FilamentUsedSensor(_Base):
    """Grams charged to the reel in the slot."""

    _attr_native_unit_of_measurement = UnitOfMass.GRAMS
    _attr_device_class = SensorDeviceClass.WEIGHT
    _attr_state_class = SensorStateClass.TOTAL_INCREASING

    def __init__(self, printer: FakePrinter, number: int) -> None:
        super().__init__(
            printer,
            number,
            f"ace_slot_{number}_filament_used",
            f"ACE slot {number} filament used",
        )

    @property
    def native_value(self) -> float:
        return round(self.printer.slots[self.number].used_g, 1)
