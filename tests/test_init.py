"""Setup, entities, devices and their lifecycle."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.typing import WebSocketGenerator

from custom_components.respool.const import DOMAIN

from .helpers import SPOOL_ID, SPOOL_ID_2, setup_respool, spool_record


async def ops(hass: HomeAssistant, *items: dict) -> list[dict]:
    manager = hass.config_entries.async_loaded_entries(DOMAIN)[0].runtime_data
    return await manager.async_apply(list(items), remember=False)


async def test_spool_device_and_entities(hass: HomeAssistant) -> None:
    entry = await setup_respool(hass)
    await ops(hass, {"type": "upsert", "spool": spool_record(location="Shelf 2")})
    await hass.async_block_till_done()

    dev_reg = dr.async_get(hass)
    device = dev_reg.async_get_device_by_identifier((DOMAIN, SPOOL_ID), entry.entry_id)
    assert device is not None
    assert device.name == "Blue PLA"
    assert device.model == "Anycubic PLA"
    assert device.sw_version is None
    assert device.hw_version is None

    ent_reg = er.async_get(hass)
    entities = {e.translation_key: e for e in er.async_entries_for_device(ent_reg, device.id)}
    assert set(entities) == {"remaining", "remaining_percent", "slot", "location", "running_low"}
    assert entities["remaining"].unique_id == f"{SPOOL_ID}_remaining"

    remaining = hass.states.get(entities["remaining"].entity_id)
    assert remaining.state == "1000.0"
    assert remaining.attributes["unit_of_measurement"] == "g"
    assert remaining.attributes["device_class"] == "weight"
    assert remaining.attributes["state_class"] == "measurement"
    assert remaining.attributes["spool_id"] == SPOOL_ID
    assert hass.states.get(entities["remaining_percent"].entity_id).state == "100.0"
    assert hass.states.get(entities["location"].entity_id).state == "Shelf 2"
    assert hass.states.get(entities["slot"].entity_id).state == "unknown"
    low = hass.states.get(entities["running_low"].entity_id)
    assert low.state == STATE_OFF
    assert low.attributes["device_class"] == "problem"

    await ops(hass, {"type": "consume", "id": SPOOL_ID, "grams": 900})
    await hass.async_block_till_done()
    assert hass.states.get(entities["remaining"].entity_id).state == "100.0"
    assert hass.states.get(entities["running_low"].entity_id).state == STATE_ON

    # Totals
    assert hass.states.get("sensor.respool_spools").state == "1"
    assert hass.states.get("sensor.respool_spools_running_low").state == "1"
    assert hass.states.get("sensor.respool_filament_on_hand").state == "100.0"
    todo = hass.states.get("todo.respool_filament_to_buy")
    assert todo.state == "1"

    # Renaming the spool renames its device.
    await ops(hass, {"type": "upsert", "spool": {"id": SPOOL_ID, "name": "Sky PLA"}})
    await hass.async_block_till_done()
    assert dev_reg.async_get(device.id).name == "Sky PLA"


async def test_a_reel_without_a_nickname_is_named_by_its_colour(hass: HomeAssistant) -> None:
    entry = await setup_respool(hass)
    manager = entry.runtime_data
    await manager.async_apply(
        [{"type": "upsert", "spool": spool_record(name="PLA", brand=None)}], remember=False
    )
    await hass.async_block_till_done()
    dev_reg = dr.async_get(hass)
    device = dev_reg.async_get_device_by_identifier((DOMAIN, SPOOL_ID), entry.entry_id)
    assert device is not None
    assert device.name == "Blue PLA"
    # The app keeps the name it sent.
    assert manager.registry.public(SPOOL_ID)["name"] == "PLA"
    assert hass.states.get("sensor.blue_pla_remaining").attributes["colors_hex"] == []


async def test_deleting_spool_removes_device_and_entities(hass: HomeAssistant) -> None:
    entry = await setup_respool(hass)
    await ops(hass, {"type": "upsert", "spool": spool_record()})
    await hass.async_block_till_done()
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    device = dev_reg.async_get_device_by_identifier((DOMAIN, SPOOL_ID), entry.entry_id)
    entity_ids = [e.entity_id for e in er.async_entries_for_device(ent_reg, device.id)]
    await ops(hass, {"type": "delete", "id": SPOOL_ID})
    await hass.async_block_till_done()
    assert dev_reg.async_get(device.id) is None
    for entity_id in entity_ids:
        assert ent_reg.async_get(entity_id) is None
        assert hass.states.get(entity_id) is None
    # The same spool can come back.
    await ops(hass, {"type": "upsert", "spool": spool_record()})
    await hass.async_block_till_done()
    assert dev_reg.async_get_device_by_identifier((DOMAIN, SPOOL_ID), entry.entry_id)


async def test_remove_device_from_ui_deletes_spool(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> None:
    assert await async_setup_component(hass, "config", {})
    entry = await setup_respool(hass)
    await ops(hass, {"type": "upsert", "spool": spool_record()})
    await hass.async_block_till_done()
    dev_reg = dr.async_get(hass)
    device = dev_reg.async_get_device_by_identifier((DOMAIN, SPOOL_ID), entry.entry_id)
    totals = dev_reg.async_get_device_by_identifier(
        (DOMAIN, f"{entry.entry_id}_totals"), entry.entry_id
    )
    client = await hass_ws_client(hass)
    await client.send_json_auto_id(
        {
            "type": "config/device_registry/remove_config_entry",
            "config_entry_id": entry.entry_id,
            "device_id": totals.id,
        }
    )
    assert not (await client.receive_json())["success"]
    await client.send_json_auto_id(
        {
            "type": "config/device_registry/remove_config_entry",
            "config_entry_id": entry.entry_id,
            "device_id": device.id,
        }
    )
    assert (await client.receive_json())["success"]
    await hass.async_block_till_done()
    assert SPOOL_ID not in entry.runtime_data.registry.spools
    assert dev_reg.async_get(device.id) is None


async def test_stale_devices_removed_on_start(hass: HomeAssistant) -> None:
    entry = await setup_respool(hass)
    await ops(hass, {"type": "upsert", "spool": spool_record()})
    await hass.async_block_till_done()
    await hass.config_entries.async_unload(entry.entry_id)
    dev_reg = dr.async_get(hass)
    stale = dev_reg.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, SPOOL_ID_2)}, name="Gone"
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert dev_reg.async_get(stale.id) is None
    assert dev_reg.async_get_device_by_identifier((DOMAIN, SPOOL_ID), entry.entry_id)


async def test_unload_reload_and_remove(hass: HomeAssistant, hass_storage: dict) -> None:
    entry = await setup_respool(hass)
    await ops(hass, {"type": "upsert", "spool": spool_record()})
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert SPOOL_ID in entry.runtime_data.registry.spools
    # Options change reloads.
    hass.config_entries.async_update_entry(entry, options=entry.options | {"low_threshold_pct": 30})
    await hass.async_block_till_done()
    assert entry.runtime_data.registry.threshold_pct == 30
    assert await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert DOMAIN not in hass_storage
