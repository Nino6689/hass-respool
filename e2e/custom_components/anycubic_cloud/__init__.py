"""A stand-in for the Anycubic Cloud & LAN integration, for ReSpool's E2E run only.

Written from scratch for this test. It mirrors only the public interface
ReSpool reads (entity keys, unique_ids, attributes, the ACE device below the
printer, and the slot actions' fields), with values from a real Kobra S1 + ACE
Pro. It contains no code from the real integration.

`anycubic_cloud.fake_print` adds grams to a slot's filament_used counter, as a
finished print would.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from homeassistant.config_entries import SOURCE_IMPORT, ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse, callback
from homeassistant.helpers import config_validation as cv, device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.typing import ConfigType
import voluptuous as vol

DOMAIN = "anycubic_cloud"
MAC = "A4E88D000001"
SIGNAL = f"{DOMAIN}_update"
PLATFORMS = [Platform.NUMBER, Platform.SENSOR]
CONFIG_SCHEMA = vol.Schema({DOMAIN: dict}, extra=vol.ALLOW_EXTRA)
MATERIALS = ("pla", "petg", "abs", "pacf", "pc", "asa", "hips", "pa", "pla_se")


@dataclass
class AceSlot:
    """One ACE slot."""

    number: int
    material: str | None
    color_hex: str | None
    sku: str | None
    loaded: bool
    used_g: float = 0.0
    spool_weight_g: float = 1000.0


@dataclass
class FakePrinter:
    """State of the fake printer."""

    slots: dict[int, AceSlot] = field(default_factory=dict)
    calls: list[dict[str, Any]] = field(default_factory=list)


def _initial_slots() -> dict[int, AceSlot]:
    return {
        1: AceSlot(1, "PLA", "#2196F3", "AHPLGY-106-A30001", True),
        2: AceSlot(2, "PLA", "#F0F0ED", "AHPLGY-106-D77983", True),
        3: AceSlot(3, "PLA", "#212721", None, True, spool_weight_g=750.0),
        4: AceSlot(4, None, None, None, False),
    }


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Create the config entry from YAML."""
    if DOMAIN in config and not hass.config_entries.async_entries(DOMAIN):
        hass.async_create_task(
            hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_IMPORT}, data={})
        )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Create the printer and ACE devices, entities and actions."""
    printer = FakePrinter(slots=_initial_slots())
    entry.runtime_data = printer
    dev_reg = dr.async_get(hass)
    printer_device = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, MAC)},
        manufacturer="Anycubic",
        name="Anycubic Kobra S1",
        model="Kobra S1",
    )
    dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, f"{MAC}-ace-0")},
        manufacturer="Anycubic",
        name="Anycubic Kobra S1 ACE Pro",
        model="ACE Pro",
        via_device_id=printer_device.id,
    )
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    @callback
    def set_slot(material: str, call: ServiceCall) -> None:
        slot = printer.slots[int(call.data["slot_number"]) + 4 * int(call.data["box_id"])]
        printer.calls.append({"action": f"multi_color_box_set_slot_{material}", **call.data})
        red, green, blue = (
            int(call.data[k]) for k in ("slot_color_red", "slot_color_green", "slot_color_blue")
        )
        slot.material = material.upper().replace("_", " ")
        slot.color_hex = f"#{red:02X}{green:02X}{blue:02X}"
        slot.sku = None
        async_dispatcher_send(hass, SIGNAL)

    schema = vol.Schema(
        {
            vol.Required("config_entry"): cv.string,
            vol.Required("device_id"): cv.string,
            vol.Required("box_id"): vol.All(vol.Coerce(int), vol.Range(min=0, max=1)),
            vol.Required("slot_number"): vol.All(vol.Coerce(int), vol.Range(min=1, max=4)),
            vol.Required("slot_color_red"): vol.All(vol.Coerce(int), vol.Range(min=0, max=255)),
            vol.Required("slot_color_green"): vol.All(vol.Coerce(int), vol.Range(min=0, max=255)),
            vol.Required("slot_color_blue"): vol.All(vol.Coerce(int), vol.Range(min=0, max=255)),
        }
    )

    def handler(material: str) -> Callable[[ServiceCall], None]:
        @callback
        def handle(call: ServiceCall) -> None:
            set_slot(material, call)

        return handle

    for material in MATERIALS:
        hass.services.async_register(
            DOMAIN, f"multi_color_box_set_slot_{material}", handler(material), schema=schema
        )

    @callback
    def fake_print(call: ServiceCall) -> None:
        printer.slots[int(call.data["slot_number"])].used_g += float(call.data["grams"])
        async_dispatcher_send(hass, SIGNAL)

    hass.services.async_register(
        DOMAIN,
        "fake_print",
        fake_print,
        schema=vol.Schema(
            {
                vol.Required("slot_number"): vol.All(vol.Coerce(int), vol.Range(min=1, max=4)),
                vol.Required("grams"): vol.Coerce(float),
            }
        ),
    )

    @callback
    def calls(call: ServiceCall) -> dict[str, Any]:
        return {"calls": printer.calls}

    hass.services.async_register(
        DOMAIN, "fake_calls", calls, supports_response=SupportsResponse.ONLY
    )
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
