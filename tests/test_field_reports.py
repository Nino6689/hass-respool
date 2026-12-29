"""Replay field reports (docs/FIELD_REPORTS.md) through the matching adapter.

Each `tests/fixtures/field/<adapter>/<case>.json` holds the devices, registry
entries and states of a printer, in the shape of the `printer_integrations`
section of ReSpool's diagnostics, then the spools and bindings to start with,
the later states to replay, and the slots and charges expected at the end.
`subentries` gives ReSpool's custom slots and OctoPrint connections (made up:
never a real address or key), and a step's `http` what the printer's own API
answers from then on (OctoPrint's /api/job, from the adapter's `jobs` in
diagnostics).
"""

from __future__ import annotations

from datetime import timedelta
import json
from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.components.diagnostics import (
    get_diagnostics_for_config_entry,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker
from pytest_homeassistant_custom_component.typing import ClientSessionGenerator

from custom_components.respool.adapters import ADAPTER_CLASSES
from custom_components.respool.config_flow import default_options
from custom_components.respool.const import DOMAIN, EVENT_CONSUMED

from .helpers import add_anycubic

FIELD = Path(__file__).parent / "fixtures" / "field"
CASES = sorted(FIELD.glob("*/*.json"))


def substitute(value: Any, devices: dict[str, str]) -> Any:
    """Replace "{device:<fixture id>}" with the device id the replay created."""
    if isinstance(value, str):
        for fixture_id, real_id in devices.items():
            value = value.replace(f"{{device:{fixture_id}}}", real_id)
        return value
    if isinstance(value, list):
        return [substitute(item, devices) for item in value]
    if isinstance(value, dict):
        return {key: substitute(item, devices) for key, item in value.items()}
    return value


def set_states(hass: HomeAssistant, states: list[dict[str, Any]]) -> None:
    """Set states as a dump has them; a state without attributes keeps the current ones."""
    for item in states:
        attributes = item.get("attributes")
        if attributes is None:
            current = hass.states.get(item["entity_id"])
            attributes = dict(current.attributes) if current else {}
        hass.states.async_set(item["entity_id"], item["state"], attributes)


async def build_printers(hass: HomeAssistant, case: dict[str, Any]) -> dict[str, str]:
    """Create config entries, devices and registry entries; return fixture → real device ids."""
    entities = case.get("entities", [])
    entries: dict[str, MockConfigEntry] = {}
    for platform in sorted({e["platform"] for e in entities}):
        entries[platform] = MockConfigEntry(domain=platform, title=platform)
        entries[platform].add_to_hass(hass)
        hass.config.components.add(platform)
    device_platform = {e["device_id"]: e["platform"] for e in entities if e.get("device_id")}
    dev_reg = dr.async_get(hass)
    devices: dict[str, str] = {}
    for spec in case.get("devices", []):
        platform = device_platform.get(spec["id"]) or next(iter(entries))
        device = dev_reg.async_get_or_create(
            config_entry_id=entries[platform].entry_id,
            identifiers={(platform, spec["id"])},
            name=spec.get("name"),
            manufacturer=spec.get("manufacturer"),
            model=spec.get("model"),
            via_device_id=devices.get(spec.get("via_device_id") or ""),
        )
        if spec.get("name_by_user"):
            device = dev_reg.async_update_device(device.id, name_by_user=spec["name_by_user"])
        devices[spec["id"]] = device.id
    ent_reg = er.async_get(hass)
    for spec in entities:
        domain, object_id = spec["entity_id"].split(".", 1)
        disabled = spec.get("disabled_by")
        entry = ent_reg.async_get_or_create(
            domain,
            spec["platform"],
            spec["unique_id"],
            suggested_object_id=object_id,
            config_entry=entries[spec["platform"]],
            device_id=devices.get(spec.get("device_id") or ""),
            translation_key=spec.get("translation_key"),
            disabled_by=er.RegistryEntryDisabler(disabled) if disabled else None,
        )
        assert entry.entity_id == spec["entity_id"], "entity ids in a case must be unique"
    set_states(hass, case.get("states", []))
    return devices


def test_every_adapter_has_a_field_case() -> None:
    covered = {path.parent.name for path in CASES}
    assert {cls.key for cls in ADAPTER_CLASSES} <= covered


@pytest.mark.parametrize(
    ("adapter", "case"),
    [(p.parent.name, json.loads(p.read_text())) for p in CASES],
    ids=[f"{p.parent.name}/{p.stem}" for p in CASES],
)
async def test_field_report(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker, adapter: str, case: dict[str, Any]
) -> None:
    devices = await build_printers(hass, case)
    case = substitute(case, devices)

    respool = MockConfigEntry(
        domain=DOMAIN,
        title="ReSpool",
        data={},
        options=default_options() | case.get("options", {}),
        subentries_data=case.get("subentries", []),
    )
    respool.add_to_hass(hass)
    assert await hass.config_entries.async_setup(respool.entry_id)
    await hass.async_block_till_done()
    manager = respool.runtime_data
    if manual := case.get("manual_slots"):
        manager.registry.manual_slots.update(manual)
        manager.async_slots_changed()
        await hass.async_block_till_done()

    events = async_capture_events(hass, EVENT_CONSUMED)
    results = await manager.async_apply(case.get("ops", []), remember=False)
    assert all(r["ok"] for r in results), results
    await hass.async_block_till_done()

    for step in case.get("steps", []):
        if "http" in step:
            # What a printer's own API answers from now on (OctoPrint's /api/job).
            aioclient_mock.clear_requests()
            for answer in step["http"]:
                aioclient_mock.get(answer["url"], json=answer.get("json"))
        set_states(hass, step.get("states", []))
        await hass.async_block_till_done()
        if seconds := step.get("advance"):
            async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
            await hass.async_block_till_done()

    expect = case["expect"]
    slots = {s["slot_id"]: s for s in manager.public_slots()}
    assert any(s["adapter"] == adapter for s in slots.values()), f"no {adapter} slot"
    if "slot_count" in expect:
        assert sum(s["adapter"] == adapter for s in slots.values()) == expect["slot_count"]
    for wanted in expect.get("slots", []):
        assert wanted["slot_id"] in slots, f"missing {wanted['slot_id']}"
        actual = slots[wanted["slot_id"]]
        assert actual["adapter"] == adapter
        for key, value in wanted.items():
            assert actual[key] == value, f"{wanted['slot_id']} {key}: {actual[key]!r}"

    charges = [dict(event.data) for event in events]
    assert len(charges) == len(expect.get("charges", [])), charges
    for actual, wanted in zip(charges, expect.get("charges", []), strict=True):
        assert actual["id"] == wanted["id"]
        assert actual["source"] == wanted["source"]
        assert actual["slot_id"] == wanted["slot_id"]
        assert actual["grams"] == pytest.approx(wanted["grams"], abs=0.01)
    for spool_id, grams in expect.get("consumed", {}).items():
        assert manager.registry.spools[spool_id].consumed_g == pytest.approx(grams, abs=0.01)


async def test_diagnostics_snapshot_has_the_fixture_shape(
    hass: HomeAssistant, hass_client: ClientSessionGenerator
) -> None:
    """What a tester sends (diagnostics) is what a case holds."""
    printer = add_anycubic(hass)
    slot_1 = printer.entities["ace_slot_1"]
    set_states(
        hass,
        [
            {
                "entity_id": slot_1,
                "state": hass.states.get(slot_1).state,
                "attributes": hass.states.get(slot_1).attributes
                | {"entity_picture": "/api/image_proxy/x?token=secret", "serial_number": "SN123"},
            }
        ],
    )
    hass.states.async_set("sensor.ender3_filament_used", "1", {"unit_of_measurement": "g"})
    hass.states.async_set("input_number.ender3_left", "80")
    hass.states.async_set("sensor.unrelated", "1")
    hass.states.async_set("input_number.unrelated", "1")
    # A printer integration's camera, and a sensor no adapter reads: neither
    # may reach a file people post on GitHub, nor may a picture or a serial.
    camera = er.async_get(hass).async_get_or_create(
        "camera", "anycubic_cloud", "A4E88D000001-camera", device_id=printer.printer_device.id
    )
    hass.states.async_set(
        camera.entity_id,
        "idle",
        {"access_token": "secret", "entity_picture": "/api/camera_proxy/x?token=secret"},
    )
    picture = er.async_get(hass).async_get_or_create(
        "sensor", "anycubic_cloud", "A4E88D000001-job_preview", device_id=printer.printer_device.id
    )
    hass.states.async_set(picture.entity_id, "secret")
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="ReSpool",
        data={},
        options=default_options(),
        subentries_data=[
            {
                "subentry_id": "ender3",
                "subentry_type": "custom_slot",
                "title": "Ender 3",
                "unique_id": None,
                "data": {
                    "name": "Ender 3",
                    "used_entity": "sensor.ender3_filament_used",
                    "remaining_entity": "input_number.ender3_left",
                    "remaining_unit": "percent",
                    "used_measure": "mass",
                    "used_mode": "cumulative",
                },
            }
        ],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    data = await get_diagnostics_for_config_entry(hass, hass_client, entry)
    snapshot = data["printer_integrations"]
    # Parents before the units under them.
    assert [d["id"] for d in snapshot["devices"]] == [
        printer.printer_device.id,
        printer.devices["ace"].id,
    ]
    assert set(snapshot["devices"][1]) == {
        "id",
        "name",
        "name_by_user",
        "manufacturer",
        "model",
        "via_device_id",
    }
    entity = next(e for e in snapshot["entities"] if e["entity_id"].endswith("ace_slot_1"))
    assert entity == {
        "entity_id": entity["entity_id"],
        "platform": "anycubic_cloud",
        "unique_id": "A4E88D000001-ace_slot_1",
        "translation_key": "ace_slot_1",
        "device_id": printer.devices["ace"].id,
        "disabled_by": None,
    }
    state_ids = {s["entity_id"] for s in snapshot["states"]}
    assert "sensor.ender3_filament_used" in state_ids  # followed by a custom slot
    assert "input_number.ender3_left" in state_ids
    assert not {"sensor.unrelated", "input_number.unrelated"} & state_ids
    slot_state = next(s for s in snapshot["states"] if s["entity_id"] == entity["entity_id"])
    assert slot_state["attributes"]["sku"] == "AHPLGY-106-A30001"
    assert camera.entity_id not in state_ids
    assert camera.entity_id not in {e["entity_id"] for e in snapshot["entities"]}
    assert picture.entity_id not in state_ids
    assert picture.entity_id not in {e["entity_id"] for e in snapshot["entities"]}
    assert "entity_picture" not in slot_state["attributes"]
    assert slot_state["attributes"]["serial_number"] == "**REDACTED**"
    assert "secret" not in str(data)
