"""Helpers that build fake printer integrations from fixtures."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.respool.config_flow import default_options
from custom_components.respool.const import DOMAIN

FIXTURES = Path(__file__).parent / "fixtures"


def load_fixture(name: str) -> Any:
    """Load a JSON fixture."""
    return json.loads((FIXTURES / name).read_text())


async def setup_respool(
    hass: HomeAssistant,
    options: dict[str, Any] | None = None,
    subentries: list[dict[str, Any]] | None = None,
) -> MockConfigEntry:
    """Set up ReSpool with default options (plus overrides) and subentries."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="ReSpool",
        data={},
        options=default_options() | (options or {}),
        subentries_data=subentries or [],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


@dataclass
class FakePrinter:
    """Registry ids and entity ids of a fake printer integration."""

    config_entry: MockConfigEntry
    printer_device: dr.DeviceEntry
    unit_devices: list[dr.DeviceEntry] = field(default_factory=list)
    entities: dict[str, str] = field(default_factory=dict)  # key -> entity_id
    devices: dict[str, dr.DeviceEntry] = field(default_factory=dict)


def add_entity(
    hass: HomeAssistant,
    printer: FakePrinter,
    *,
    domain: str,
    platform: str,
    unique_id: str,
    key: str,
    entity_id: str,
    state: str,
    attributes: dict[str, Any] | None = None,
    device: dr.DeviceEntry | None = None,
    translation_key: str | None = None,
    disabled: bool = False,
) -> str:
    """Register an entity and set its state."""
    ent_reg = er.async_get(hass)
    entry = ent_reg.async_get_or_create(
        domain,
        platform,
        unique_id,
        suggested_object_id=entity_id.split(".", 1)[1],
        config_entry=printer.config_entry,
        device_id=(device or printer.printer_device).id,
        translation_key=translation_key,
        disabled_by=er.RegistryEntryDisabler.INTEGRATION if disabled else None,
    )
    if not disabled:
        hass.states.async_set(entry.entity_id, state, attributes or {})
    printer.entities[key] = entry.entity_id
    return entry.entity_id


def add_anycubic(
    hass: HomeAssistant, *, with_used: bool = False, mark_loaded: bool = True
) -> FakePrinter:
    """Add an Anycubic Kobra S1 + ACE Pro shaped like the house fixture."""
    fixture = load_fixture("anycubic_house.json")
    config_entry = MockConfigEntry(domain="anycubic_cloud", title="Anycubic")
    config_entry.add_to_hass(hass)
    if mark_loaded:
        hass.config.components.add("anycubic_cloud")
    dev_reg = dr.async_get(hass)
    mac = fixture["printer"]["machine_mac"]
    printer_device = dev_reg.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={("anycubic_cloud", mac)},
        name=fixture["printer"]["name"],
        model=fixture["printer"]["model"],
    )
    ace = dev_reg.async_get_or_create(
        config_entry_id=config_entry.entry_id,
        identifiers={("anycubic_cloud", f"{mac}-ace")},
        name=fixture["ace"]["name"],
        model=fixture["ace"]["model"],
        via_device_id=printer_device.id,
    )
    printer = FakePrinter(config_entry, printer_device, [ace])
    printer.devices = {"printer": printer_device, "ace": ace}
    for item in fixture["states"]:
        if not item["key"].startswith("ace_slot_"):
            continue
        add_entity(
            hass,
            printer,
            domain=item["domain"],
            platform="anycubic_cloud",
            unique_id=f"{mac}-{item['key']}",
            key=item["key"],
            entity_id=item["entity_id"],
            state=item["state"],
            attributes=item["attributes"],
            device=ace,
            translation_key=item["key"],
        )
    if with_used:
        for number in range(1, 5):
            key = f"ace_slot_{number}_filament_used"
            add_entity(
                hass,
                printer,
                domain="sensor",
                platform="anycubic_cloud",
                unique_id=f"{mac}-{key}",
                key=key,
                entity_id=f"sensor.anycubic_kobra_s1_ace_pro_{key}",
                state="0.0",
                attributes={"unit_of_measurement": "g", "state_class": "total_increasing"},
                device=ace,
                translation_key=key,
            )
    return printer


def add_from_fixture(hass: HomeAssistant, name: str, *, mark_loaded: bool = True) -> FakePrinter:
    """Add a fake printer integration from a fixture with devices and entities."""
    fixture = load_fixture(name)
    platform = fixture["platform"]
    config_entry = MockConfigEntry(domain=platform, title=platform)
    config_entry.add_to_hass(hass)
    if mark_loaded:
        hass.config.components.add(platform)
    dev_reg = dr.async_get(hass)
    devices: dict[str, dr.DeviceEntry] = {}
    for key, spec in fixture["devices"].items():
        via = devices[spec["via"]].id if spec.get("via") else None
        devices[key] = dev_reg.async_get_or_create(
            config_entry_id=config_entry.entry_id,
            identifiers={(platform, spec["identifier"])},
            name=spec["name"],
            model=spec.get("model"),
            via_device_id=via,
        )
    printer = FakePrinter(config_entry, devices["printer"], list(devices.values()))
    printer.devices = devices
    for item in fixture["entities"]:
        add_entity(
            hass,
            printer,
            domain=item["domain"],
            platform=platform,
            unique_id=item["unique_id"],
            key=item["key"],
            entity_id=item["entity_id"],
            state=item["state"],
            attributes=item["attributes"],
            device=devices[item["device"]],
            translation_key=item.get("translation_key"),
        )
    return printer


def set_state(hass: HomeAssistant, entity_id: str, state: str, **attrs: Any) -> None:
    """Change a state, keeping existing attributes unless overridden."""
    current = hass.states.get(entity_id)
    attributes = dict(current.attributes) if current else {}
    attributes.update(attrs)
    hass.states.async_set(entity_id, state, attributes)


SPOOL_ID = "6f1c1d1e-6b1a-5a4c-9c55-2a1d3f4e5a6b"
SPOOL_ID_2 = "0b9a7f3e-1c2d-4e5f-8a9b-0c1d2e3f4a5b"


def spool_record(**overrides: Any) -> dict[str, Any]:
    """A typical app record for a ReSpool ACE reel."""
    return {
        "id": SPOOL_ID,
        "name": "Blue PLA",
        "brand": "Anycubic",
        "material": "PLA",
        "color_hex": "#2196F3",
        "full_g": 1000,
        "empty_spool_g": 180,
        "tag_uids": ["04A1B2C3D4E5F6"],
        "tag_format": "anycubic_ace",
        "aliases": {"anycubic_sku": "AHPLGY-106-A30001"},
    } | overrides
