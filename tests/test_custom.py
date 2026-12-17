"""Custom slots: config subentries describing a slot of any printer."""

from __future__ import annotations

from datetime import timedelta
from types import MappingProxyType
from typing import Any

from homeassistant.config_entries import SOURCE_USER, ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.respool.adapters.common import mm_to_grams
from custom_components.respool.adapters.custom import printing_value, truth
from custom_components.respool.adapters.meter import SETTLE_SECONDS
from custom_components.respool.const import DOMAIN, EVENT_CONSUMED

from .helpers import SPOOL_ID, add_anycubic, set_state, setup_respool, spool_record

USED = "sensor.ender_used"
PRINTING = "binary_sensor.ender_printing"
MATERIAL = "sensor.ender_material"


def manager(hass: HomeAssistant):
    return hass.config_entries.async_loaded_entries(DOMAIN)[0].runtime_data


def entry(hass: HomeAssistant) -> MockConfigEntry:
    return hass.config_entries.async_entries(DOMAIN)[0]


def slots(hass: HomeAssistant) -> list[dict[str, Any]]:
    return [s for s in manager(hass).public_slots() if s["adapter"] == "custom"]


def consumed(hass: HomeAssistant) -> float:
    return round(manager(hass).registry.spools[SPOOL_ID].consumed_g, 3)


async def start_flow(hass: HomeAssistant) -> dict[str, Any]:
    result = await hass.config_entries.subentries.async_init(
        (entry(hass).entry_id, "custom_slot"), context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    return result


def form(**values: Any) -> dict[str, Any]:
    return {
        "remaining_unit": "percent",
        "used_measure": "mass",
        "used_mode": "cumulative",
    } | values


async def add_slot(hass: HomeAssistant, **values: Any) -> str:
    """Add a custom slot through the flow and return its subentry id."""
    before = set(entry(hass).subentries)
    result = await start_flow(hass)
    result = await hass.config_entries.subentries.async_configure(result["flow_id"], form(**values))
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    await hass.async_block_till_done()
    (subentry_id,) = set(entry(hass).subentries) - before
    return subentry_id


async def bind(hass: HomeAssistant, slot_id: str, **record: Any) -> None:
    await manager(hass).async_apply(
        [
            {"type": "upsert", "spool": spool_record(aliases={}, **record)},
            {"type": "assign", "id": SPOOL_ID, "slot_id": slot_id},
        ],
        remember=False,
    )
    await hass.async_block_till_done()


async def change(hass: HomeAssistant, entity_id: str, state: str, **attrs: Any) -> None:
    set_state(hass, entity_id, state, **attrs)
    await hass.async_block_till_done()


async def settle(hass: HomeAssistant) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=SETTLE_SECONDS + 1))
    await hass.async_block_till_done()


def test_state_words() -> None:
    assert truth("On") is True
    assert truth("loaded") is True
    assert truth("off") is False
    assert truth("maybe") is None
    assert truth(None) is None
    assert printing_value("Printing") is True
    assert printing_value("paused") is True
    assert printing_value("idle") is False
    assert printing_value(None) is None


async def test_flow_errors_and_an_active_slot(hass: HomeAssistant) -> None:
    await setup_respool(hass)
    hass.states.async_set(USED, "100", {"unit_of_measurement": "g"})
    result = await start_flow(hass)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], form(name="  ")
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"name": "name_required", "base": "no_entities"}
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], form(name="Ender 3", used_entity=USED)
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Ender 3"
    await hass.async_block_till_done()
    (subentry,) = entry(hass).subentries.values()
    # Not in the entity registry: kept as an entity id.
    assert subentry.data["used_entity"] == USED
    (slot,) = slots(hass)
    assert slot["slot_id"] == f"custom:{subentry.subentry_id}:active:0:0"
    assert slot["kind"] == "active"
    assert slot["label"] == "Ender 3 · Active spool"
    assert slot["loaded"] is False
    adapter = next(a for a in manager(hass).info()["adapters"] if a["key"] == "custom")
    assert adapter["support"] == "manual"
    assert adapter["ready"] is True


async def test_active_slot_charges_increases_only(hass: HomeAssistant) -> None:
    await setup_respool(hass)
    hass.states.async_set(USED, "0.100", {"unit_of_measurement": "kg"})
    subentry_id = await add_slot(hass, name="Ender 3", used_entity=USED)
    slot_id = f"custom:{subentry_id}:active:0:0"
    await bind(hass, slot_id)
    events = async_capture_events(hass, EVENT_CONSUMED)
    await change(hass, USED, "0.112")
    assert consumed(hass) == 12.0
    assert events[-1].data["source"] == "print"
    await change(hass, USED, "unavailable")
    await change(hass, USED, "0.115")
    assert consumed(hass) == 15.0
    # A drop is a reset: re-based, never charged back or negative.
    await change(hass, USED, "0.0")
    assert consumed(hass) == 15.0
    await change(hass, USED, "0.004")
    assert consumed(hass) == 19.0
    await change(hass, USED, "not a number")
    assert consumed(hass) == 19.0
    assert slots(hass)[0]["loaded"] is True


async def test_per_print_length_with_a_printing_entity(hass: HomeAssistant) -> None:
    await setup_respool(hass)
    hass.states.async_set(USED, "0", {"unit_of_measurement": "mm"})
    hass.states.async_set(PRINTING, "off")
    subentry_id = await add_slot(
        hass,
        name="Ender 3",
        used_entity=USED,
        used_measure="length",
        used_mode="per_print",
        printing_entity=PRINTING,
    )
    slot_id = f"custom:{subentry_id}:active:0:0"
    await bind(hass, slot_id, material="PETG", density=1.27, diameter_mm=1.75)
    events = async_capture_events(hass, EVENT_CONSUMED)
    await change(hass, PRINTING, "on")
    await change(hass, USED, "500")
    await change(hass, USED, "1000")
    await change(hass, PRINTING, "off")
    assert events == []
    await settle(hass)
    spool = manager(hass).registry.spools[SPOOL_ID]
    assert consumed(hass) == round(mm_to_grams(1000, spool), 3)
    assert len(events) == 1
    # The next print starts the figure from zero again.
    await change(hass, PRINTING, "on")
    await change(hass, USED, "200")
    await change(hass, PRINTING, "off")
    await settle(hass)
    assert consumed(hass) == round(mm_to_grams(1200, spool), 3)


async def test_material_slot_reports_and_releases(hass: HomeAssistant) -> None:
    await setup_respool(hass)
    hass.states.async_set(MATERIAL, "PLA")
    hass.states.async_set("sensor.ender_colour", "on", {"color_hex": "#ff0000"})
    hass.states.async_set("sensor.ender_left", "0.4", {"unit_of_measurement": "kg"})
    hass.states.async_set(USED, "10", {"unit_of_measurement": "g"})
    subentry_id = await add_slot(
        hass,
        name="Ender holder",
        material_entity=MATERIAL,
        color_entity="sensor.ender_colour",
        remaining_entity="sensor.ender_left",
        remaining_unit="grams",
        used_entity=USED,
    )
    slot_id = f"custom:{subentry_id}:slot:0:0"
    (slot,) = slots(hass)
    assert slot["slot_id"] == slot_id
    assert slot["kind"] == "slot"
    assert slot["label"] == "Ender holder"
    assert slot["printer"] == "Ender holder"
    assert slot["loaded"] is True
    assert slot["material"] == "PLA"
    assert slot["color_hex"] == "#FF0000"
    assert slot["reported_remaining_g"] == 400.0
    assert slot["reported_remaining_pct"] is None
    await bind(hass, slot_id)
    events = async_capture_events(hass, EVENT_CONSUMED)
    await change(hass, USED, "15")
    assert events[-1].data["source"] == "custom"
    assert consumed(hass) == 5.0
    await change(hass, MATERIAL, "Empty")
    slot = slots(hass)[0]
    assert slot["loaded"] is False
    assert slot["material"] is None
    assert slot["reported_remaining_g"] is None
    # Taken out: the binding goes, as for any slot.
    assert manager(hass).registry.spools[SPOOL_ID].slot_id is None
    await change(hass, MATERIAL, "unavailable")
    assert slots(hass)[0]["loaded"] is None


async def test_loaded_entity_and_percent(hass: HomeAssistant) -> None:
    await setup_respool(hass)
    hass.states.async_set("binary_sensor.runout", "on")
    hass.states.async_set("sensor.left_pct", "42")
    hass.states.async_set("sensor.colour", "#00ff00")
    await add_slot(
        hass,
        name="Prusa MK3",
        loaded_entity="binary_sensor.runout",
        remaining_entity="sensor.left_pct",
        color_entity="sensor.colour",
    )
    (slot,) = slots(hass)
    assert slot["kind"] == "slot"
    assert slot["loaded"] is True
    assert slot["material"] is None
    assert slot["color_hex"] == "#00FF00"
    assert slot["reported_remaining_pct"] == 42.0
    await change(hass, "binary_sensor.runout", "off")
    assert slots(hass)[0]["loaded"] is False


async def test_edit_keeps_the_spool_and_restarts_the_meter(hass: HomeAssistant) -> None:
    await setup_respool(hass)
    hass.states.async_set(USED, "100", {"unit_of_measurement": "g"})
    hass.states.async_set("sensor.other_used", "900", {"unit_of_measurement": "g"})
    hass.states.async_set(MATERIAL, "PLA")
    subentry_id = await add_slot(hass, name="Ender 3", used_entity=USED)
    await bind(hass, f"custom:{subentry_id}:active:0:0")

    result = await entry(hass).start_subentry_reconfigure_flow(hass, subentry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"],
        form(name="Ender 3 holder", material_entity=MATERIAL, used_entity="sensor.other_used"),
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert entry(hass).subentries[subentry_id].title == "Ender 3 holder"
    # Active spool became a material slot: the spool moved with it.
    assert manager(hass).registry.spools[SPOOL_ID].slot_id == f"custom:{subentry_id}:slot:0:0"
    assert slots(hass)[0]["spool_id"] == SPOOL_ID
    # The new figure starts afresh: 900 g is not charged as 800 g of usage.
    assert consumed(hass) == 0
    await change(hass, "sensor.other_used", "903")
    assert consumed(hass) == 3.0


async def test_reconfigure_form_shows_entity_ids(hass: HomeAssistant) -> None:
    await setup_respool(hass)
    ent_reg = er.async_get(hass)
    registered = ent_reg.async_get_or_create("sensor", "test", "used-1", suggested_object_id="u1")
    hass.states.async_set(registered.entity_id, "1", {"unit_of_measurement": "g"})
    subentry_id = await add_slot(hass, name="Ender 3", used_entity=registered.entity_id)
    # Stored by registry id, so a rename keeps working.
    assert entry(hass).subentries[subentry_id].data["used_entity"] == registered.id
    result = await entry(hass).start_subentry_reconfigure_flow(hass, subentry_id)
    schema = result["data_schema"].schema
    suggested = {
        str(key): key.description.get("suggested_value")
        for key in schema
        if key.description and "suggested_value" in key.description
    }
    assert suggested["used_entity"] == registered.entity_id

    await bind(hass, f"custom:{subentry_id}:active:0:0")
    ent_reg.async_update_entity(registered.entity_id, new_entity_id="sensor.renamed_used")
    await hass.async_block_till_done()
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=2))
    await hass.async_block_till_done()
    hass.states.async_set("sensor.renamed_used", "1", {"unit_of_measurement": "g"})
    await change(hass, "sensor.renamed_used", "6")
    assert consumed(hass) == 5.0


async def test_delete_unbinds_the_spool(hass: HomeAssistant) -> None:
    await setup_respool(hass)
    hass.states.async_set(USED, "1", {"unit_of_measurement": "g"})
    subentry_id = await add_slot(hass, name="Ender 3", used_entity=USED)
    await bind(hass, f"custom:{subentry_id}:active:0:0")
    assert hass.config_entries.async_remove_subentry(entry(hass), subentry_id)
    await hass.async_block_till_done()
    assert slots(hass) == []
    assert manager(hass).registry.spools[SPOOL_ID].slot_id is None
    assert subentry_id not in manager(hass).registry.adapter_state["custom"].get("meters", {})


async def test_no_entity_is_read_twice(hass: HomeAssistant) -> None:
    printer = add_anycubic(hass, with_used=True)
    await setup_respool(hass)
    claimed = printer.entities["ace_slot_1_filament_used"]
    result = await start_flow(hass)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], form(name="ACE again", used_entity=claimed)
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"used_entity": "entity_claimed"}
    assert result["description_placeholders"]["adapter"] == "Anycubic"

    # Added some other way (or the other integration came later): left out at runtime.
    hass.states.async_set(USED, "1", {"unit_of_measurement": "g"})
    hass.config_entries.async_add_subentry(
        entry(hass),
        ConfigSubentry(
            data=MappingProxyType(
                form(name="ACE again", used_entity=USED, material_entity=claimed)
            ),
            subentry_type="custom_slot",
            title="ACE again",
            unique_id=None,
        ),
    )
    await hass.async_block_till_done()
    (slot,) = slots(hass)
    assert "Left out" in slot["write_note"]
    assert claimed in slot["write_note"]
    adapter = manager(hass).adapters["custom"]
    assert all(t.entity_id != claimed for t in adapter.tracked.values())
    assert adapter.diagnostics()["skipped"]


async def test_one_figure_one_slot(hass: HomeAssistant) -> None:
    await setup_respool(hass)
    hass.states.async_set(USED, "1", {"unit_of_measurement": "g"})
    await add_slot(hass, name="Ender 3", used_entity=USED)
    result = await start_flow(hass)
    result = await hass.config_entries.subentries.async_configure(
        result["flow_id"], form(name="Ender 3 again", used_entity=USED)
    )
    assert result["errors"] == {"used_entity": "used_in_another_slot"}


async def test_disabled_or_missing_entities_are_skipped(hass: HomeAssistant) -> None:
    await setup_respool(hass)
    ent_reg = er.async_get(hass)
    disabled = ent_reg.async_get_or_create(
        "sensor",
        "test",
        "off-1",
        suggested_object_id="off",
        disabled_by=er.RegistryEntryDisabler.USER,
    )
    hass.config_entries.async_add_subentry(
        entry(hass),
        ConfigSubentry(
            data=MappingProxyType(
                form(name="Odd", used_entity=disabled.id, material_entity="0123456789abcdef")
            ),
            subentry_type="custom_slot",
            title="Odd",
            unique_id=None,
        ),
    )
    await hass.async_block_till_done()
    assert manager(hass).adapters["custom"].tracked == {}
    (slot,) = slots(hass)
    assert slot["loaded"] is None


@pytest.mark.parametrize("unit", ["furlong"])
async def test_unknown_unit_is_ignored(hass: HomeAssistant, unit: str) -> None:
    await setup_respool(hass)
    hass.states.async_set(USED, "1", {"unit_of_measurement": unit})
    subentry_id = await add_slot(hass, name="Ender 3", used_entity=USED, used_measure="length")
    await bind(hass, f"custom:{subentry_id}:active:0:0")
    await change(hass, USED, "100")
    assert consumed(hass) == 0
