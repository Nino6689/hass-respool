"""Creality, Elegoo and PrusaLink adapters, on fixtures shaped like their upstream entities."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    async_capture_events,
    async_fire_time_changed,
    async_mock_service,
)

from custom_components.respool.adapters.base import WriteError
from custom_components.respool.adapters.common import mm_to_grams
from custom_components.respool.const import DOMAIN, EVENT_CONSUMED
from custom_components.respool.models import SpoolEntry

from .helpers import SPOOL_ID, SPOOL_ID_2, add_from_fixture, set_state, setup_respool, spool_record


def manager(hass: HomeAssistant):
    return hass.config_entries.async_loaded_entries(DOMAIN)[0].runtime_data


async def apply(hass: HomeAssistant, *ops: dict) -> list[dict]:
    results = await manager(hass).async_apply(list(ops), remember=False)
    await hass.async_block_till_done()
    return results


def consumed(hass: HomeAssistant, spool_id: str = SPOOL_ID) -> float:
    return round(manager(hass).registry.spools[spool_id].consumed_g, 3)


def test_mm_to_grams() -> None:
    spool = SpoolEntry(record={"id": SPOOL_ID, "created_at": "2026-12-17T00:00:00+00:00"})
    # 1 m of 1.75 mm PLA is about 2.98 g.
    assert mm_to_grams(1000, spool) == pytest.approx(2.98, abs=0.01)
    spool.record.update(material="PETG", diameter_mm=2.85)
    assert mm_to_grams(1000, spool) == pytest.approx(8.10, abs=0.01)
    spool.record.update(material="Mystery")
    assert mm_to_grams(1000, spool) > 0


# ------------------------------------------------------------------ Creality


def cfs(printer, kind: str, box: int, slot: int) -> str:
    return f"creality:{printer.printer_device.id}:{kind}:{box}:{slot}"


async def test_creality_slots_and_length_consumption(hass: HomeAssistant) -> None:
    printer = add_from_fixture(hass, "creality_k2.json")
    await setup_respool(hass)
    slots = {s["slot_id"]: s for s in manager(hass).public_slots()}
    assert len(slots) == 5
    first = slots[cfs(printer, "cfs", 1, 0)]
    assert first["label"] == "CFS 1 · Slot 1"
    assert first["printer"] == "K2 Plus"
    assert first["material"] == "PLA"
    assert first["color_hex"] == "#FFFFFF"
    assert first["reported_remaining_pct"] == 80
    # spool_key / rfid name a material, not a reel: never a key.
    assert first["printer_key"] == {}
    assert slots[cfs(printer, "cfs", 1, 3)]["loaded"] is False
    assert slots[cfs(printer, "ext", 0, 0)]["label"] == "External spool"
    assert first["can_write"] is False

    await apply(
        hass,
        {"type": "upsert", "spool": spool_record(aliases={})},
        {"type": "assign", "id": SPOOL_ID, "slot_id": cfs(printer, "cfs", 1, 0)},
    )
    length = printer.entities["length"]
    set_state(hass, length, "100.0")  # cm
    await hass.async_block_till_done()
    assert consumed(hass) == pytest.approx(2.98, abs=0.01)
    # Per-job counter: a drop is a reset.
    set_state(hass, length, "0.0")
    set_state(hass, length, "10.0")
    await hass.async_block_till_done()
    assert consumed(hass) == pytest.approx(3.28, abs=0.01)
    # Another slot feeding: charged to whatever is bound there (nothing).
    set_state(hass, printer.entities["active"], "box_1_slot_2")
    set_state(hass, length, "50.0")
    set_state(hass, printer.entities["active"], "external")
    set_state(hass, length, "60.0")
    set_state(hass, printer.entities["active"], "unknown")
    set_state(hass, length, "70.0")
    set_state(hass, printer.entities["active"], "garbage")
    set_state(hass, length, "80.0")
    await hass.async_block_till_done()
    assert consumed(hass) == pytest.approx(3.28, abs=0.01)
    # With length tracking present, percent drops are ignored.
    set_state(hass, printer.entities["box1_slot0_percent"], "70")
    await hass.async_block_till_done()
    assert consumed(hass) == pytest.approx(3.28, abs=0.01)


async def test_creality_percent_fallback(hass: HomeAssistant) -> None:
    printer = add_from_fixture(hass, "creality_k2.json")
    er.async_get(hass).async_remove(printer.entities["length"])
    await setup_respool(hass)
    await apply(
        hass,
        {"type": "upsert", "spool": spool_record(aliases={})},
        {"type": "assign", "id": SPOOL_ID, "slot_id": cfs(printer, "cfs", 1, 0)},
    )
    percent = printer.entities["box1_slot0_percent"]
    set_state(hass, percent, "75")
    await hass.async_block_till_done()
    assert consumed(hass) == 50.0
    set_state(hass, percent, "90")
    set_state(hass, percent, "80", spool_key="other")
    await hass.async_block_till_done()
    assert consumed(hass) == 50.0


async def test_creality_write(hass: HomeAssistant) -> None:
    printer = add_from_fixture(hass, "creality_k2.json")
    calls = async_mock_service(hass, "ha_creality_ws", "set_cfs_material")
    await setup_respool(hass)
    results = await apply(
        hass,
        {
            "type": "upsert",
            "spool": spool_record(
                aliases={},
                brand="eSUN",
                material="PETG",
                color_hex="#2E7D32",
                nozzle_min_c=230,
                nozzle_max_c=250,
            ),
        },
        {"type": "assign", "id": SPOOL_ID, "slot_id": cfs(printer, "cfs", 1, 2)},
    )
    assert results[1]["write"]["ok"] is True
    assert calls[0].data == {
        "device_id": printer.printer_device.id,
        "box_id": 1,
        "slot_id": 2,
        "type": "PETG",
        "vendor": "eSUN",
        "name": "Blue PLA",
        "color": "#2e7d32",
        "min_temp": 230,
        "max_temp": 250,
    }
    hass.services.async_remove("ha_creality_ws", "set_cfs_material")

    async def busy(call: ServiceCall) -> None:
        raise ServiceValidationError("printing")

    hass.services.async_register("ha_creality_ws", "set_cfs_material", busy)
    results = await apply(
        hass, {"type": "assign", "id": SPOOL_ID, "slot_id": cfs(printer, "cfs", 1, 1)}
    )
    assert results[0]["write"]["ok"] is False
    results = await apply(
        hass,
        {"type": "upsert", "spool": {"id": SPOOL_ID, "material": None}},
        {"type": "assign", "id": SPOOL_ID, "slot_id": cfs(printer, "cfs", 1, 0)},
    )
    assert "no material" in results[1]["write"]["error"]


async def test_creality_writes_off_and_no_action(hass: HomeAssistant) -> None:
    add_from_fixture(hass, "creality_k2.json")
    await setup_respool(hass, {"allow_printer_writes": False})
    assert "turned off" in manager(hass).public_slots()[0]["write_note"]
    adapter = manager(hass).adapters["creality"]
    spool = SpoolEntry(
        record={"id": SPOOL_ID, "created_at": "2026-12-17T00:00:00+00:00", "material": "PLA"}
    )
    # Upstream action missing: refused with a reason, never a crash.
    with pytest.raises(WriteError, match="no set_cfs_material"):
        await adapter.async_write_slot(adapter.slots()[0], spool)


# -------------------------------------------------------------------- Elegoo


def canvas(printer, tray: int) -> str:
    return f"elegoo:{printer.printer_device.id}:canvas:0:{tray}"


async def finish_task(hass: HomeAssistant, printer, grams: dict[int, float], task: str) -> None:
    for n in range(1, 5):
        value = grams.get(n)
        set_state(
            hass,
            printer.entities[f"a{n}_grams"],
            str(value) if value else "unknown",
            task_id=task,
            print_result="complete",
            usage="whole_print" if value else None,
        )
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=5))
    await hass.async_block_till_done()


async def test_elegoo_canvas(hass: HomeAssistant) -> None:
    printer = add_from_fixture(hass, "elegoo_cc.json")
    events = async_capture_events(hass, EVENT_CONSUMED)
    await setup_respool(hass)
    slots = {s["slot_id"]: s for s in manager(hass).public_slots()}
    assert len(slots) == 4
    assert slots[canvas(printer, 0)]["label"] == "Canvas · Slot 1"
    assert slots[canvas(printer, 0)]["material"] == "PLA"
    assert slots[canvas(printer, 0)]["color_hex"] == "#FF0000"
    assert slots[canvas(printer, 3)]["loaded"] is False
    assert slots[canvas(printer, 0)]["can_write"] is False

    await apply(
        hass,
        {"type": "upsert", "spool": spool_record(aliases={})},
        {"type": "upsert", "spool": spool_record(id=SPOOL_ID_2, aliases={})},
        {"type": "assign", "id": SPOOL_ID, "slot_id": canvas(printer, 2)},
        {"type": "assign", "id": SPOOL_ID_2, "slot_id": canvas(printer, 1)},
    )
    status = printer.entities["print_status"]
    tray = printer.entities["active_tray"]

    # Single tool, fed from tray 3: charged to tray 3.
    set_state(hass, status, "printing")
    set_state(hass, tray, "02")
    set_state(hass, status, "complete")
    await finish_task(hass, printer, {1: 15.25}, "task-1")
    assert consumed(hass) == 15.25
    # The same task reported again (restart, reload) is charged once.
    await finish_task(hass, printer, {1: 15.25}, "task-1")
    assert consumed(hass) == 15.25

    # Two tools on trays 1 and 2: tool order matches tray order.
    set_state(hass, status, "printing")
    set_state(hass, tray, "00")
    set_state(hass, tray, "01")
    set_state(hass, status, "complete")
    await finish_task(hass, printer, {1: 3.0, 2: 4.5}, "task-2")
    assert consumed(hass, SPOOL_ID_2) == 4.5

    # Tools and trays don't line up: charge nothing.
    set_state(hass, status, "printing")
    set_state(hass, tray, "02")
    set_state(hass, tray, "03")
    set_state(hass, status, "complete")
    count = len(events)
    await finish_task(hass, printer, {1: 3.0, 2: 4.5}, "task-3")
    assert len(events) == count

    # No tray seen, one tool and one loaded tray... four are loaded here: nothing.
    set_state(hass, status, "printing")
    set_state(hass, status, "complete")
    await finish_task(hass, printer, {1: 1.0}, "task-4")
    assert len(events) == count
    # Mixed task ids are not charged.
    set_state(hass, printer.entities["a1_grams"], "2", task_id="x", usage="whole_print")
    set_state(hass, printer.entities["a2_grams"], "2", task_id="y", usage="whole_print")
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=10))
    await hass.async_block_till_done()
    assert len(events) == count
    await hass.config_entries.async_unload(manager(hass).entry.entry_id)


async def test_elegoo_without_canvas(hass: HomeAssistant) -> None:
    printer = add_from_fixture(hass, "elegoo_cc.json")
    ent_reg = er.async_get(hass)
    for key in list(printer.entities):
        if key.endswith(("_attributes", "_color")) or key == "active_tray":
            ent_reg.async_remove(printer.entities[key])
    await setup_respool(hass)
    slots = manager(hass).public_slots()
    assert [s["label"] for s in slots] == ["Spool holder"]
    await apply(
        hass,
        {"type": "upsert", "spool": spool_record(aliases={})},
        {"type": "assign", "id": SPOOL_ID, "slot_id": slots[0]["slot_id"]},
    )
    await finish_task(hass, printer, {1: 10.0, 2: 2.5}, "t")
    assert consumed(hass) == 12.5


async def test_elegoo_single_loaded_tray_without_activity(hass: HomeAssistant) -> None:
    printer = add_from_fixture(hass, "elegoo_cc.json")
    for n in (2, 3):
        set_state(hass, printer.entities[f"a{n}_attributes"], "PLA", enabled=False)
    er.async_get(hass).async_remove(printer.entities["active_tray"])
    await setup_respool(hass)
    await apply(
        hass,
        {"type": "upsert", "spool": spool_record(aliases={})},
        {"type": "assign", "id": SPOOL_ID, "slot_id": canvas(printer, 0)},
    )
    await finish_task(hass, printer, {1: 7.0}, "only-tray")
    assert consumed(hass) == 7.0


# ----------------------------------------------------------------- PrusaLink


async def test_prusalink(hass: HomeAssistant) -> None:
    printer = add_from_fixture(hass, "prusalink_core_one.json")
    await setup_respool(hass)
    slot = manager(hass).public_slots()[0]
    assert slot["slot_id"] == f"prusalink:{printer.printer_device.id}:tool:0:0"
    assert slot["label"] == "Tool 1"
    assert slot["material"] == "PETG"
    assert slot["loaded"] is True
    assert slot["can_write"] is False
    assert "reports no filament use" in slot["write_note"]
    set_state(hass, printer.entities["material"], "---")
    await hass.async_block_till_done()
    assert manager(hass).public_slots()[0]["loaded"] is False
    hass.states.async_set(printer.entities["material"], "unavailable")
    await hass.async_block_till_done()
    assert manager(hass).public_slots()[0]["loaded"] is None


async def test_adapters_can_be_turned_off(hass: HomeAssistant) -> None:
    add_from_fixture(hass, "prusalink_core_one.json")
    await setup_respool(hass, {"adapter_prusalink": False})
    assert manager(hass).public_slots() == []
    assert "prusalink" not in [a["key"] for a in manager(hass).info()["adapters"]]
