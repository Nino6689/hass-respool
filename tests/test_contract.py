"""The ReSpool slot contract (docs/SLOT_CONTRACT.md) and its adapter."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.respool.adapters.contract import contract_attrs
from custom_components.respool.const import DOMAIN, EVENT_CONSUMED
from custom_components.respool.models import respool_id_from_uid

from .helpers import (
    SPOOL_ID,
    SPOOL_ID_2,
    FakePrinter,
    add_anycubic,
    add_entity,
    add_from_fixture,
    set_state,
    setup_respool,
    spool_record,
)

UID = "04A1B2C3D4E5F6"
SKU = "AHPEBW-102-A7F3C2"


def manager(hass: HomeAssistant):
    return hass.config_entries.async_loaded_entries(DOMAIN)[0].runtime_data


def slot_id(printer: FakePrinter, number: int) -> str:
    return f"contract:{printer.devices['box'].id}:slot:0:{number}"


def contract_slots(hass: HomeAssistant) -> dict[str, dict]:
    return {s["slot_id"]: s for s in manager(hass).public_slots() if s["adapter"] == "contract"}


def consumed(hass: HomeAssistant, spool_id: str = SPOOL_ID) -> float:
    return round(manager(hass).registry.spools[spool_id].consumed_g, 3)


async def apply(hass: HomeAssistant, *ops: dict) -> list[dict]:
    results = await manager(hass).async_apply(list(ops), remember=False)
    await hass.async_block_till_done()
    return results


async def change(hass: HomeAssistant, entity_id: str, state: str, **attrs) -> None:
    set_state(hass, entity_id, state, **attrs)
    await hass.async_block_till_done()


async def rediscover(hass: HomeAssistant) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=2))
    await hass.async_block_till_done()


def test_contract_attrs() -> None:
    class S:
        def __init__(self, **attributes) -> None:
            self.attributes = attributes

    assert contract_attrs(None) is None
    assert contract_attrs(S(slot=1)) is None
    assert contract_attrs(S(respool_slot_contract=True, slot=1)) is None
    assert contract_attrs(S(respool_slot_contract="1", slot=1)) is None
    assert contract_attrs(S(respool_slot_contract=0, slot=1)) is None
    assert contract_attrs(S(respool_slot_contract=1, slot=-1)) is None
    assert contract_attrs(S(respool_slot_contract=1, slot=True)) is None
    assert contract_attrs(S(respool_slot_contract=1)) is None
    assert contract_attrs(S(respool_slot_contract=2, slot=0)) is not None


async def test_slots_from_contract_entities(hass: HomeAssistant) -> None:
    printer = add_from_fixture(hass, "contract_acme_x1.json")
    await setup_respool(hass)
    slots = contract_slots(hass)
    assert list(slots) == [slot_id(printer, n) for n in (1, 2, 3, 4)]
    first = slots[slot_id(printer, 1)]
    assert first["printer"] == "Acme X1"
    assert first["unit"] == "Box 1"
    assert first["label"] == "Box 1 · Slot 1"
    assert first["kind"] == "slot"
    assert first["loaded"] is True
    assert first["material"] == "PLA"
    assert first["color_hex"] == "#2196F3"
    assert first["reported_remaining_pct"] == 63
    assert first["reported_remaining_g"] == 630.0
    assert first["printer_key"] == {"tag_uid": UID}
    assert first["can_write"] is False
    second = slots[slot_id(printer, 2)]
    assert second["color_hex"] == "#FFFFFF"  # first of colors_hex
    assert second["printer_key"] == {"sku": SKU}
    empty = slots[slot_id(printer, 3)]
    assert empty["loaded"] is False
    assert empty["unit"] == "Acme X1 Box"  # no unit attribute: the box device
    assert empty["label"] == "Acme X1 Box · Slot 3"
    assert empty["material"] is None
    offline = slots[slot_id(printer, 4)]
    assert offline["loaded"] is None
    assert offline["printer_key"] == {}
    adapter = next(a for a in manager(hass).info()["adapters"] if a["key"] == "contract")
    assert adapter == {
        "key": "contract",
        "name": "ReSpool slot contract",
        "ready": True,
        "support": "source",
    }
    tracked = manager(hass).adapters["contract"].tracked.values()
    assert all("nozzle" not in t.entity_id for t in tracked)


async def test_identity_binds_and_releases(hass: HomeAssistant) -> None:
    printer = add_from_fixture(hass, "contract_acme_x1.json")
    await setup_respool(hass)
    # tag_uid: the ReSpool ID derived from the UID; sku: the ACE alias the app writes.
    derived = respool_id_from_uid(UID)
    await apply(
        hass,
        {"type": "upsert", "spool": spool_record(id=derived, tag_uids=[], aliases={})},
        {"type": "upsert", "spool": spool_record(id=SPOOL_ID_2, tag_uids=[])},
    )
    registry = manager(hass).registry
    assert registry.spools[derived].slot_id == slot_id(printer, 1)
    assert registry.spools[derived].record["slot"]["source"] == "printer"
    await apply(
        hass,
        {"type": "upsert", "spool": spool_record(id=SPOOL_ID_2, aliases={"anycubic_sku": SKU})},
    )
    assert registry.spools[SPOOL_ID_2].slot_id == slot_id(printer, 2)
    # Another reel turns up in slot 2: the binding goes.
    await change(hass, printer.entities["box_slot_2"], "PETG", sku="OTHER-000001")
    assert registry.spools[SPOOL_ID_2].slot_id is None
    # Slot 1 emptied: released like any slot.
    await change(hass, printer.entities["box_slot_1"], "Empty", loaded=False)
    assert registry.spools[derived].slot_id is None


async def test_tag_uid_matches_listed_tags_and_conflicts(hass: HomeAssistant) -> None:
    printer = add_from_fixture(hass, "contract_acme_x1.json")
    await setup_respool(hass)
    await apply(hass, {"type": "upsert", "spool": spool_record(tag_uids=[UID.lower()])})
    registry = manager(hass).registry
    assert registry.spools[SPOOL_ID].slot_id == slot_id(printer, 1)
    await change(hass, printer.entities["box_slot_1"], "PLA", tag_uid="04FFFFFFFFFFFF")
    assert registry.spools[SPOOL_ID].slot_id is None
    assert registry.key_conflicts(registry.spools[SPOOL_ID], "tag_uid", UID) is False
    assert registry.find_by_printer_key("tag_uid", "zz") is None
    assert registry.find_by_printer_key("sku", "nope") is None


async def test_usage_from_attribute_and_named_sensor(hass: HomeAssistant) -> None:
    printer = add_from_fixture(hass, "contract_acme_x1.json")
    await setup_respool(hass)
    events = async_capture_events(hass, EVENT_CONSUMED)
    await apply(
        hass,
        {"type": "upsert", "spool": spool_record(aliases={})},
        {"type": "assign", "id": SPOOL_ID, "slot_id": slot_id(printer, 1)},
        {"type": "upsert", "spool": spool_record(id=SPOOL_ID_2, aliases={"anycubic_sku": SKU})},
    )
    slot1 = printer.entities["box_slot_1"]
    await change(hass, slot1, "PLA", filament_used_g=420.0)
    assert consumed(hass) == 7.5
    assert events[-1].data["source"] == "contract"
    # A drop is a new reel: nothing charged, counting restarts from there.
    await change(hass, slot1, "PLA", filament_used_g=0.0)
    await change(hass, slot1, "PLA", filament_used_g=2.0)
    assert consumed(hass) == 9.5
    await change(hass, slot1, "unavailable")
    await change(hass, slot1, "PLA", filament_used_g=3.0)
    assert consumed(hass) == 10.5

    used = printer.entities["box_slot_2_used"]
    await change(hass, used, "104.0")
    assert consumed(hass, SPOOL_ID_2) == 4.0
    await change(hass, used, "0.105", unit_of_measurement="kg")
    assert consumed(hass, SPOOL_ID_2) == 5.0
    # With a sensor named, the attribute is ignored.
    await change(hass, printer.entities["box_slot_2"], "PETG", filament_used_g=999.0)
    assert consumed(hass, SPOOL_ID_2) == 5.0


async def test_usage_while_home_assistant_was_down(hass: HomeAssistant) -> None:
    printer = add_from_fixture(hass, "contract_acme_x1.json")
    entry = await setup_respool(hass)
    await apply(
        hass,
        {"type": "upsert", "spool": spool_record(aliases={})},
        {"type": "assign", "id": SPOOL_ID, "slot_id": slot_id(printer, 1)},
    )
    assert await hass.config_entries.async_unload(entry.entry_id)
    await change(hass, printer.entities["box_slot_1"], "PLA", filament_used_g=430.0)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert consumed(hass) == 17.5


async def test_late_attribute_and_named_sensor_change(hass: HomeAssistant) -> None:
    printer = add_from_fixture(hass, "contract_acme_x1.json")
    late = add_entity(
        hass,
        printer,
        domain="sensor",
        platform="acme_printer",
        unique_id="X1-0001-box1-slot5",
        key="box_slot_5",
        entity_id="sensor.acme_x1_box_slot_5",
        state="unavailable",
        attributes={},
        device=printer.devices["box"],
    )
    await setup_respool(hass)
    assert len(contract_slots(hass)) == 4
    await change(hass, late, "ABS", respool_slot_contract=1, slot=5, loaded=True)
    await rediscover(hass)
    assert contract_slots(hass)[slot_id(printer, 5)]["material"] is None  # no material attr
    assert len(contract_slots(hass)) == 5
    # Losing the attribute drops the slot.
    hass.states.async_set(late, "ABS", {})
    await hass.async_block_till_done()
    await rediscover(hass)
    assert len(contract_slots(hass)) == 4

    # A slot that starts naming another used sensor follows it.
    await apply(
        hass,
        {"type": "upsert", "spool": spool_record(aliases={})},
        {"type": "assign", "id": SPOOL_ID, "slot_id": slot_id(printer, 1)},
    )
    hass.states.async_set("sensor.extra_used", "50", {"unit_of_measurement": "g"})
    await change(
        hass, printer.entities["box_slot_1"], "PLA", filament_used_entity="sensor.extra_used"
    )
    await rediscover(hass)
    await change(hass, "sensor.extra_used", "53")
    assert consumed(hass) == 3.0


async def test_entities_another_adapter_reads_stay_there(hass: HomeAssistant) -> None:
    printer = add_anycubic(hass, with_used=True)
    slot1 = printer.entities["ace_slot_1"]
    used1 = printer.entities["ace_slot_1_filament_used"]
    # An Anycubic integration that also adopted the contract.
    set_state(hass, slot1, "PLA", respool_slot_contract=1, slot=1, filament_used_entity=used1)
    entry = await setup_respool(hass)
    assert contract_slots(hass) == {}
    assert manager(hass).adapters["contract"].tracked == {}
    # A foreign slot entity that names Anycubic's used sensor: the sensor stays with Anycubic.
    acme = add_from_fixture(hass, "contract_acme_x1.json")
    await change(hass, acme.entities["box_slot_3"], "Empty", filament_used_entity=used1)
    await rediscover(hass)
    assert all(t.entity_id != used1 for t in manager(hass).adapters["contract"].tracked.values())

    # With the Anycubic adapter off, the contract adapter reads the ACE slot instead.
    hass.config_entries.async_update_entry(
        entry, options=dict(entry.options) | {"adapter_anycubic": False}
    )
    await hass.async_block_till_done()
    ace = {k: v for k, v in contract_slots(hass).items() if printer.printer_device.id not in k}
    assert any(s["printer"] == "Anycubic Kobra S1" for s in ace.values())


async def test_duplicates_and_deviceless_entities(hass: HomeAssistant) -> None:
    printer = add_from_fixture(hass, "contract_acme_x1.json")
    add_entity(
        hass,
        printer,
        domain="sensor",
        platform="acme_printer",
        unique_id="X1-0001-box1-slot1-copy",
        key="dup",
        entity_id="sensor.acme_x1_zz_duplicate",
        state="PLA",
        attributes={"respool_slot_contract": 1, "slot": 1},
        device=printer.devices["box"],
    )
    ent_reg = er.async_get(hass)
    loose = ent_reg.async_get_or_create("sensor", "acme_printer", "loose-1")
    hass.states.async_set(loose.entity_id, "PLA", {"respool_slot_contract": 1, "slot": 9})
    await setup_respool(hass)
    assert len(contract_slots(hass)) == 4
    tracked = manager(hass).adapters["contract"].tracked.values()
    assert all(t.entity_id not in ("sensor.acme_x1_zz_duplicate", loose.entity_id) for t in tracked)
    diagnostics = manager(hass).adapters["contract"].diagnostics()
    assert len(diagnostics["entities"]) == 4


async def test_identity_without_loaded_counts_as_loaded(hass: HomeAssistant) -> None:
    printer = add_from_fixture(hass, "contract_acme_x1.json")
    slot2 = printer.entities["box_slot_2"]
    attrs = {k: v for k, v in hass.states.get(slot2).attributes.items() if k != "loaded"}
    hass.states.async_set(slot2, "PETG", attrs)
    await setup_respool(hass)
    assert contract_slots(hass)[slot_id(printer, 2)]["loaded"] is True
    await apply(hass, {"type": "upsert", "spool": spool_record(aliases={"anycubic_sku": SKU})})
    assert manager(hass).registry.spools[SPOOL_ID].slot_id == slot_id(printer, 2)
    # Without an identity, an absent loaded stays unknown.
    hass.states.async_set(slot2, "PETG", {k: v for k, v in attrs.items() if k != "sku"})
    await hass.async_block_till_done()
    assert contract_slots(hass)[slot_id(printer, 2)]["loaded"] is None


async def test_claimed_marked_entity_does_not_keep_rediscovering(hass: HomeAssistant) -> None:
    printer = add_anycubic(hass)
    slot1 = printer.entities["ace_slot_1"]
    set_state(hass, slot1, "PLA", respool_slot_contract=1, slot=1)
    await setup_respool(hass)
    await rediscover(hass)  # let setup's own registry changes settle
    adapter = manager(hass).adapters["contract"]
    calls = 0
    original = adapter.collect

    def counting_collect():
        nonlocal calls
        calls += 1
        return original()

    adapter.collect = counting_collect
    for n in range(3):
        await change(hass, slot1, "PLA", consumables_percent=50 + n)
        await rediscover(hass)
    assert calls == 0
