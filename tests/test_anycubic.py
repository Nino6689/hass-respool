"""Anycubic ACE adapter, driven by the sanitised house fixture."""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er, issue_registry as ir
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    async_capture_events,
    async_fire_time_changed,
    async_mock_service,
)

from custom_components.respool.adapters.anycubic import slot_action_for
from custom_components.respool.const import DOMAIN, EVENT_CONSUMED

from .helpers import (
    SPOOL_ID,
    SPOOL_ID_2,
    add_anycubic,
    add_entity,
    set_state,
    setup_respool,
    spool_record,
)

SKU_SLOT1 = "AHPLGY-106-A30001"


def manager(hass: HomeAssistant):
    return hass.config_entries.async_loaded_entries(DOMAIN)[0].runtime_data


def slot_id(printer, unit: int, slot: int) -> str:
    return f"anycubic:{printer.printer_device.id}:ace:{unit}:{slot}"


async def apply(hass: HomeAssistant, *ops: dict) -> list[dict]:
    results = await manager(hass).async_apply(list(ops), remember=False)
    await hass.async_block_till_done()
    return results


def spool(hass: HomeAssistant, spool_id: str = SPOOL_ID) -> dict:
    return manager(hass).registry.public(spool_id)


def test_slot_action_mapping() -> None:
    assert slot_action_for("PLA") == "pla"
    assert slot_action_for("PLA+") == "pla"
    assert slot_action_for("PLA Matte") == "pla"
    assert slot_action_for("PLA SE") == "pla_se"
    assert slot_action_for("PETG") == "petg"
    assert slot_action_for("PA-CF") == "pacf"
    assert slot_action_for("PA12-CF") == "pacf"
    assert slot_action_for("Nylon") == "pa"
    assert slot_action_for("ABS") == "abs"
    assert slot_action_for("HIPS") == "hips"
    assert slot_action_for("TPU") is None
    assert slot_action_for(None) is None


async def test_slots_from_house_fixture(hass: HomeAssistant) -> None:
    printer = add_anycubic(hass)
    await setup_respool(hass)
    slots = {s["slot_id"]: s for s in manager(hass).public_slots()}
    assert list(slots) == [slot_id(printer, 0, n) for n in range(4)]
    first = slots[slot_id(printer, 0, 0)]
    assert first["printer"] == "Anycubic Kobra S1"
    assert first["unit"] == "ACE Pro"
    assert first["label"] == "ACE Pro · Slot 1"
    assert first["loaded"] is True
    assert first["material"] == "PLA"
    assert first["color_hex"] == "#2196F3"
    assert first["printer_key"] == {"anycubic_sku": SKU_SLOT1}
    assert first["can_write"] is False  # the fake integration has no actions yet
    assert first["kind"] == "slot"
    # Grams left as the integration reports them (…_filament_remaining).
    assert first["reported_remaining_g"] == 820.5
    assert slots[slot_id(printer, 0, 1)]["reported_remaining_g"] == 289.5
    # Slot 3 holds an untagged reel; slot 4 is unavailable in the house data.
    assert slots[slot_id(printer, 0, 2)]["printer_key"] == {}
    assert slots[slot_id(printer, 0, 3)]["loaded"] is None
    assert slots[slot_id(printer, 0, 3)]["material"] is None
    assert slots[slot_id(printer, 0, 3)]["reported_remaining_g"] is None


async def test_sku_binds_spool_and_syncs_weight(hass: HomeAssistant) -> None:
    printer = add_anycubic(hass)
    weight_calls = async_mock_service(hass, "number", "set_value")
    await setup_respool(hass)
    await apply(hass, {"type": "upsert", "spool": spool_record(full_g=750)})
    record = spool(hass)
    assert record["slot"]["slot_id"] == slot_id(printer, 0, 0)
    assert record["slot"]["source"] == "printer"
    assert record["slot"]["printer"] == "Anycubic Kobra S1"
    assert len(weight_calls) == 1
    assert weight_calls[0].data == {
        "entity_id": printer.entities["ace_slot_1_spool_weight"],
        "value": 750.0,
    }
    # The same weight is not written again.
    set_state(hass, printer.entities["ace_slot_1_spool_weight"], "750.0")
    await apply(hass, {"type": "upsert", "spool": {"id": SPOOL_ID, "name": "Again"}})
    assert len(weight_calls) == 1


async def test_no_weight_sync_without_a_full_weight(hass: HomeAssistant) -> None:
    """A spool without a full weight counts as 1000 g; that guess is never written."""
    printer = add_anycubic(hass)
    number = printer.entities["ace_slot_1_spool_weight"]
    set_state(hass, number, "750.0")
    weight_calls = async_mock_service(hass, "number", "set_value")
    await setup_respool(hass)
    record = spool_record()
    del record["full_g"]
    # Recognised by the printer itself.
    await apply(hass, {"type": "upsert", "spool": record})
    assert spool(hass)["slot"]["source"] == "printer"
    assert spool(hass)["full_g"] == 1000
    # Assigned by the user.
    await apply(
        hass,
        {"type": "unassign", "id": SPOOL_ID},
        {"type": "assign", "id": SPOOL_ID, "slot_id": slot_id(printer, 0, 1)},
    )
    assert weight_calls == []


async def test_weight_sync_failure_raises_repair(hass: HomeAssistant) -> None:
    add_anycubic(hass)

    async def fail(call: ServiceCall) -> None:
        raise HomeAssistantError("printer offline")

    hass.services.async_register("number", "set_value", fail)
    await setup_respool(hass)
    await apply(hass, {"type": "upsert", "spool": spool_record(full_g=750)})
    await hass.async_block_till_done()
    issue = ir.async_get(hass).async_get_issue(DOMAIN, "write_refused_anycubic")
    assert issue is not None
    assert issue.translation_placeholders["printer"] == "Anycubic Kobra S1"


async def test_no_weight_sync_when_writes_off(hass: HomeAssistant) -> None:
    add_anycubic(hass)
    weight_calls = async_mock_service(hass, "number", "set_value")
    async_mock_service(hass, "anycubic_cloud", "multi_color_box_set_slot_pla")
    await setup_respool(hass, {"allow_printer_writes": False})
    await apply(hass, {"type": "upsert", "spool": spool_record(full_g=750)})
    assert weight_calls == []
    slots = manager(hass).public_slots()
    assert slots[0]["can_write"] is False
    assert "turned off" in slots[0]["write_note"]


async def test_unbind_when_slot_empties_or_reel_changes(hass: HomeAssistant) -> None:
    printer = add_anycubic(hass)
    async_mock_service(hass, "number", "set_value")
    await setup_respool(hass)
    await apply(hass, {"type": "upsert", "spool": spool_record()})
    entity = printer.entities["ace_slot_1"]
    # Unavailable is not empty: the binding stays.
    hass.states.async_set(entity, "unavailable", {})
    await hass.async_block_till_done()
    assert spool(hass)["slot"] is not None
    set_state(hass, entity, "PLA", **hass.states.get(printer.entities["ace_slot_2"]).attributes)
    hass.states.async_set(
        entity, "PLA", {"slot": 1, "sku": SKU_SLOT1, "spool_loaded": True, "color_hex": "#2196F3"}
    )
    await hass.async_block_till_done()
    assert spool(hass)["slot"]["slot_id"] == slot_id(printer, 0, 0)
    set_state(hass, entity, "PLA", spool_loaded=False)
    await hass.async_block_till_done()
    assert spool(hass)["slot"] is None
    # Back in: the printer reports the SKU again and it binds again.
    set_state(hass, entity, "PLA", spool_loaded=True)
    await hass.async_block_till_done()
    assert spool(hass)["slot"]["slot_id"] == slot_id(printer, 0, 0)
    # A different SKU in the slot means a different reel.
    set_state(hass, entity, "PLA", sku="AHPLGY-106-FFFFFF")
    await hass.async_block_till_done()
    assert spool(hass)["slot"] is None


async def test_user_binding_survives_untagged_slot(hass: HomeAssistant) -> None:
    printer = add_anycubic(hass)
    await setup_respool(hass)
    await apply(
        hass,
        {"type": "upsert", "spool": spool_record(id=SPOOL_ID_2, aliases={}, color_hex="#212721")},
        {"type": "assign", "id": SPOOL_ID_2, "slot_id": slot_id(printer, 0, 2)},
    )
    assert spool(hass, SPOOL_ID_2)["slot"]["source"] == "app"
    set_state(hass, printer.entities["ace_slot_3"], "PLA", color_hex="#212722")
    await hass.async_block_till_done()
    assert spool(hass, SPOOL_ID_2)["slot"]["slot_id"] == slot_id(printer, 0, 2)
    # A printer-reported reel takes the slot over.
    await apply(hass, {"type": "upsert", "spool": spool_record(aliases={"anycubic_sku": "AHX-1"})})
    set_state(hass, printer.entities["ace_slot_3"], "PLA", sku="AHX-1")
    await hass.async_block_till_done()
    assert spool(hass)["slot"]["slot_id"] == slot_id(printer, 0, 2)
    assert spool(hass, SPOOL_ID_2)["slot"] is None


async def test_consumption_from_remaining_fallback(hass: HomeAssistant) -> None:
    printer = add_anycubic(hass)
    async_mock_service(hass, "number", "set_value")
    events = async_capture_events(hass, EVENT_CONSUMED)
    await setup_respool(hass)
    await apply(hass, {"type": "upsert", "spool": spool_record()})
    remaining = printer.entities["ace_slot_1_filament_remaining"]
    set_state(hass, remaining, "800.5")
    await hass.async_block_till_done()
    assert spool(hass)["consumed_g"] == 20.0
    assert events[-1].data["source"] == "anycubic"
    assert events[-1].data["slot_id"] == slot_id(printer, 0, 0)
    # Rises (reset, new reel, weight edit) are not usage.
    set_state(hass, remaining, "1000")
    await hass.async_block_till_done()
    assert spool(hass)["consumed_g"] == 20.0
    # A fall right after the spool weight changed is a re-base.
    set_state(hass, printer.entities["ace_slot_1_spool_weight"], "900.0")
    set_state(hass, remaining, "900")
    await hass.async_block_till_done()
    assert spool(hass)["consumed_g"] == 20.0
    with patch("custom_components.respool.adapters.anycubic.time.monotonic", return_value=10**9):
        set_state(hass, remaining, "895")
        await hass.async_block_till_done()
    assert spool(hass)["consumed_g"] == 25.0
    # Unknown states are skipped.
    hass.states.async_set(remaining, "unavailable", {})
    await hass.async_block_till_done()
    assert spool(hass)["consumed_g"] == 25.0


async def test_nothing_charged_without_a_bound_spool(hass: HomeAssistant) -> None:
    printer = add_anycubic(hass)
    events = async_capture_events(hass, EVENT_CONSUMED)
    await setup_respool(hass)
    set_state(hass, printer.entities["ace_slot_2_filament_remaining"], "200")
    await hass.async_block_till_done()
    assert events == []


async def test_consumption_from_filament_used(hass: HomeAssistant) -> None:
    printer = add_anycubic(hass, with_used=True)
    async_mock_service(hass, "number", "set_value")
    entry = await setup_respool(hass)
    await apply(hass, {"type": "upsert", "spool": spool_record()})
    used = printer.entities["ace_slot_1_filament_used"]
    set_state(hass, used, "12.5")
    await hass.async_block_till_done()
    assert spool(hass)["consumed_g"] == 12.5
    # With filament_used present, filament_remaining is ignored.
    set_state(hass, printer.entities["ace_slot_1_filament_remaining"], "700")
    await hass.async_block_till_done()
    assert spool(hass)["consumed_g"] == 12.5
    # A drop back is a meter reset (new reel), not negative usage.
    set_state(hass, used, "0")
    set_state(hass, used, "3")
    await hass.async_block_till_done()
    assert spool(hass)["consumed_g"] == 15.5

    # Usage while ReSpool was not running is charged on start.
    await hass.config_entries.async_unload(entry.entry_id)
    set_state(hass, used, "10")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert spool(hass)["consumed_g"] == 22.5


async def test_slot_write_through_anycubic_action(hass: HomeAssistant) -> None:
    printer = add_anycubic(hass)
    calls = async_mock_service(hass, "anycubic_cloud", "multi_color_box_set_slot_petg")
    async_mock_service(hass, "anycubic_cloud", "multi_color_box_set_slot_pla")
    async_mock_service(hass, "number", "set_value")
    await setup_respool(hass)
    results = await apply(
        hass,
        {
            "type": "upsert",
            "spool": spool_record(id=SPOOL_ID_2, aliases={}, material="PETG", color_hex="#2E7D32"),
        },
        {"type": "assign", "id": SPOOL_ID_2, "slot_id": slot_id(printer, 0, 2)},
    )
    assert results[1]["write"]["ok"] is True
    assert calls[0].data == {
        "config_entry": printer.config_entry.entry_id,
        "device_id": printer.printer_device.id,
        "box_id": 0,
        "slot_number": 3,
        "slot_color_red": 0x2E,
        "slot_color_green": 0x7D,
        "slot_color_blue": 0x32,
    }
    # Assigning the spool the slot already shows writes nothing.
    await apply(
        hass,
        {"type": "upsert", "spool": spool_record(aliases={}, color_hex="#212721")},
        {"type": "assign", "id": SPOOL_ID, "slot_id": slot_id(printer, 0, 2)},
    )
    assert len(calls) == 1
    assert spool(hass, SPOOL_ID_2)["slot"] is None


async def test_slot_write_errors(hass: HomeAssistant) -> None:
    printer = add_anycubic(hass)
    async_mock_service(hass, "number", "set_value")

    async def refuse(call: ServiceCall) -> None:
        raise HomeAssistantError("ACE busy")

    hass.services.async_register("anycubic_cloud", "multi_color_box_set_slot_pla", refuse)
    await setup_respool(hass)
    results = await apply(
        hass,
        {"type": "upsert", "spool": spool_record(aliases={}, color_hex="#FFFFFF")},
        {"type": "assign", "id": SPOOL_ID, "slot_id": slot_id(printer, 0, 2)},
    )
    assert results[1]["ok"] is True  # the binding stands
    assert results[1]["write"] == {"ok": False, "error": "ACE busy"}
    issues = ir.async_get(hass)
    assert issues.async_get_issue(DOMAIN, "write_refused_anycubic")

    # Materials Anycubic has no action for.
    results = await apply(
        hass,
        {"type": "upsert", "spool": spool_record(aliases={}, material="TPU")},
        {"type": "assign", "id": SPOOL_ID, "slot_id": slot_id(printer, 0, 1)},
    )
    assert "no slot action for TPU" in results[1]["write"]["error"]
    results = await apply(
        hass,
        {"type": "upsert", "spool": spool_record(aliases={}, material="PETG")},
        {"type": "assign", "id": SPOOL_ID, "slot_id": slot_id(printer, 0, 1)},
    )
    assert "multi_color_box_set_slot_petg" in results[1]["write"]["error"]
    results = await apply(
        hass,
        {"type": "upsert", "spool": spool_record(aliases={}, color_hex=None)},
        {"type": "assign", "id": SPOOL_ID, "slot_id": slot_id(printer, 0, 1)},
    )
    assert "no colour" in results[1]["write"]["error"]

    # A good write clears the notice.
    hass.services.async_remove("anycubic_cloud", "multi_color_box_set_slot_pla")
    async_mock_service(hass, "anycubic_cloud", "multi_color_box_set_slot_pla")
    results = await apply(
        hass,
        {"type": "upsert", "spool": spool_record(aliases={}, color_hex="#123456")},
        {"type": "assign", "id": SPOOL_ID, "slot_id": slot_id(printer, 0, 1)},
    )
    assert results[1]["write"]["ok"] is True
    assert issues.async_get_issue(DOMAIN, "write_refused_anycubic") is None


async def test_assign_rules(hass: HomeAssistant) -> None:
    printer = add_anycubic(hass)
    await setup_respool(hass)
    target = slot_id(printer, 0, 2)
    now = dt_util.utcnow()
    results = await apply(
        hass,
        {"type": "upsert", "spool": spool_record(aliases={})},
        {"type": "upsert", "spool": spool_record(id=SPOOL_ID_2, aliases={})},
        {"type": "assign", "id": SPOOL_ID, "slot_id": target, "bound_at": now.isoformat()},
        # An older binding (replayed from an offline queue) loses.
        {
            "type": "assign",
            "id": SPOOL_ID_2,
            "slot_id": target,
            "bound_at": (now - timedelta(hours=1)).isoformat(),
        },
        {
            "type": "assign",
            "id": SPOOL_ID,
            "slot_id": slot_id(printer, 0, 1),
            "bound_at": (now - timedelta(hours=1)).isoformat(),
        },
        {"type": "assign", "id": SPOOL_ID, "slot_id": None},
        {"type": "archive", "id": SPOOL_ID_2},
        {"type": "assign", "id": SPOOL_ID_2, "slot_id": target},
    )
    assert "newer binding exists for this slot" in results[3]["note"]
    assert "newer binding exists for this spool" in results[4]["note"]
    assert results[5]["error"] == "slot_id is required"
    assert "archived" in results[7]["error"]
    assert spool(hass)["slot"]["slot_id"] == target


async def test_rename_and_late_discovery(hass: HomeAssistant) -> None:
    await setup_respool(hass)
    assert manager(hass).public_slots() == []
    # The Anycubic integration loads after ReSpool.
    printer = add_anycubic(hass)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=2))
    await hass.async_block_till_done()
    assert len(manager(hass).public_slots()) == 4
    async_mock_service(hass, "number", "set_value")
    await apply(hass, {"type": "upsert", "spool": spool_record()})
    first = slot_id(printer, 0, 0)
    assert spool(hass)["slot"]["slot_id"] == first

    # Renaming entities keeps the slot id and the binding, and the new
    # entity ids are followed.
    ent_reg = er.async_get(hass)
    old = printer.entities["ace_slot_1_filament_remaining"]
    attrs = dict(hass.states.get(old).attributes)
    ent_reg.async_update_entity(old, new_entity_id="sensor.my_renamed_remaining")
    hass.states.async_remove(old)
    hass.states.async_set("sensor.my_renamed_remaining", "820.5", attrs)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=4))
    await hass.async_block_till_done()
    assert spool(hass)["slot"]["slot_id"] == first
    hass.states.async_set("sensor.my_renamed_remaining", "810.5", attrs)
    await hass.async_block_till_done()
    assert spool(hass)["consumed_g"] == 10.0


async def test_second_ace_unit(hass: HomeAssistant) -> None:
    printer = add_anycubic(hass)
    dev_reg = dr.async_get(hass)
    second = dev_reg.async_get_or_create(
        config_entry_id=printer.config_entry.entry_id,
        identifiers={("anycubic_cloud", "A4E88D000001-ace2")},
        name="Anycubic Kobra S1 ACE Pro 2",
        model="ACE Pro",
        via_device_id=printer.printer_device.id,
    )
    add_entity(
        hass,
        printer,
        domain="sensor",
        platform="anycubic_cloud",
        unique_id="A4E88D000001-ace_slot_6",
        key="ace_slot_6",
        entity_id="sensor.anycubic_kobra_s1_ace_pro_2_ace_slot_6",
        state="PETG",
        attributes={
            "slot": 6,
            "sku": "AHPEBW-102-8E52B1",
            "spool_loaded": True,
            "color_hex": "#FFFFFF",
        },
        device=second,
        translation_key="ace_slot_6",
    )
    # Disabled entities are ignored, unrelated ones too.
    add_entity(
        hass,
        printer,
        domain="sensor",
        platform="anycubic_cloud",
        unique_id="A4E88D000001-ace_slot_7",
        key="ace_slot_7",
        entity_id="sensor.disabled_slot",
        state="PLA",
        device=second,
        translation_key="ace_slot_7",
        disabled=True,
    )
    add_entity(
        hass,
        printer,
        domain="sensor",
        platform="anycubic_cloud",
        unique_id="A4E88D000001-job_name",
        key="job_name",
        entity_id="sensor.job_name",
        state="x",
        translation_key="job_name",
    )
    await setup_respool(hass)
    slots = {s["slot_id"]: s for s in manager(hass).public_slots()}
    unit2 = slots[slot_id(printer, 1, 1)]
    assert unit2["unit"] == "ACE Pro 2"
    assert unit2["label"] == "ACE Pro 2 · Slot 2"
    assert unit2["printer_key"] == {"anycubic_sku": "AHPEBW-102-8E52B1"}
    assert len(slots) == 5


@pytest.mark.parametrize(
    ("unique_id", "translation_key", "domain"),
    [
        ("B0B0B0B0B0B0-ace_slot_2", None, "sensor"),  # no translation key: unique_id
        ("B0B0B0B0B0B0-ace_slot_2_spool_weight", None, "sensor"),  # wrong domain
        ("B0B0B0B0B0B0-ace_slot_0", None, "sensor"),  # no slot 0
    ],
)
async def test_classification_edges(
    hass: HomeAssistant, unique_id: str, translation_key: str | None, domain: str
) -> None:
    printer = add_anycubic(hass, mark_loaded=False)
    entry_ = er.async_get(hass).async_get_or_create(
        domain,
        "anycubic_cloud",
        unique_id,
        config_entry=printer.config_entry,
        device_id=printer.devices["ace"].id,
        translation_key=translation_key,
    )
    await setup_respool(hass)
    adapter = manager(hass).adapters["anycubic"]
    assert adapter.ready is False
    tracked = adapter.tracked.get(entry_.id)
    if unique_id.endswith("ace_slot_2"):
        assert tracked is not None
        assert tracked.role == "slot"
    else:
        assert tracked is None


async def test_slot_write_crash_does_not_fail_the_batch(hass: HomeAssistant) -> None:
    """A bug in the printer integration's action is a refused write, not a failed op."""
    printer = add_anycubic(hass)
    async_mock_service(hass, "number", "set_value")

    async def crash(call: ServiceCall) -> None:
        raise RuntimeError("boom")

    hass.services.async_register("anycubic_cloud", "multi_color_box_set_slot_pla", crash)
    await setup_respool(hass)
    results = await apply(
        hass,
        {"type": "upsert", "spool": spool_record(aliases={}, color_hex="#FFFFFF")},
        {"type": "assign", "id": SPOOL_ID, "slot_id": slot_id(printer, 0, 2)},
        {"type": "measure", "id": SPOOL_ID, "measured_g": 500},
    )
    assert [r["ok"] for r in results] == [True, True, True]
    assert results[1]["write"] == {
        "ok": False,
        "error": "The printer integration failed: RuntimeError: boom",
    }
    assert spool(hass)["slot"]["slot_id"] == slot_id(printer, 0, 2)
    assert ir.async_get(hass).async_get_issue(DOMAIN, "write_refused_anycubic")


async def test_user_binding_to_empty_slot_waits_for_the_reel(hass: HomeAssistant) -> None:
    """Tag a reel, choose its slot, then load it: the choice must not vanish."""
    printer = add_anycubic(hass)
    await setup_respool(hass)
    empty = printer.entities["ace_slot_4"]
    set_state(hass, empty, "PLA", spool_loaded=False)
    await hass.async_block_till_done()
    await apply(
        hass,
        {"type": "upsert", "spool": spool_record(id=SPOOL_ID_2, aliases={}, color_hex="#212721")},
        {"type": "assign", "id": SPOOL_ID_2, "slot_id": slot_id(printer, 0, 3)},
    )
    # Another update while still empty: the binding stays.
    set_state(hass, empty, "PLA", spool_loaded=False, color_hex="#000001")
    await hass.async_block_till_done()
    assert spool(hass, SPOOL_ID_2)["slot"]["slot_id"] == slot_id(printer, 0, 3)
    # Loaded, then taken out: now it goes.
    set_state(hass, empty, "PLA", spool_loaded=True)
    await hass.async_block_till_done()
    assert spool(hass, SPOOL_ID_2)["slot"]["slot_id"] == slot_id(printer, 0, 3)
    set_state(hass, empty, "PLA", spool_loaded=False)
    await hass.async_block_till_done()
    assert spool(hass, SPOOL_ID_2)["slot"] is None
