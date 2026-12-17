"""Bambu Lab adapter, on fixtures shaped like greghesp/ha-bambulab v3.0.1 entities."""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import async_mock_service

from custom_components.respool.adapters.bambu import profile_for, weight_key_to_position
from custom_components.respool.const import DOMAIN

from .helpers import SPOOL_ID, SPOOL_ID_2, add_from_fixture, set_state, setup_respool, spool_record

TRAY1_UUID = "0123456789ABCDEF0123456789ABCDEF"


def manager(hass: HomeAssistant):
    return hass.config_entries.async_loaded_entries(DOMAIN)[0].runtime_data


async def apply(hass: HomeAssistant, *ops: dict) -> list[dict]:
    results = await manager(hass).async_apply(list(ops), remember=False)
    await hass.async_block_till_done()
    return results


def bambu_spool(**overrides) -> dict:
    return (
        spool_record(
            name="Bambu PLA Basic white",
            brand="Bambu Lab",
            tag_format="bambu",
            aliases={"bambu_tray_uuid": TRAY1_UUID},
        )
        | overrides
    )


def sid(printer, kind: str, unit: int, tray: int) -> str:
    return f"bambu:{printer.printer_device.id}:{kind}:{unit}:{tray}"


def test_weight_names_and_profiles() -> None:
    assert weight_key_to_position("AMS 1 Tray 1") == ("ams", 0, 0)
    assert weight_key_to_position("AMS 2 Tray 4") == ("ams", 1, 3)
    assert weight_key_to_position("AMS HT 1") == ("ams", 128, 0)
    assert weight_key_to_position("AMS 3H Tray 9") == ("ams_3h", 0, 8)
    assert weight_key_to_position("External Spool") == ("ext", 0, 0)
    assert weight_key_to_position("External Spool 2") == ("ext", 1, 0)
    assert weight_key_to_position("friendly_name") is None
    assert profile_for("PLA") == ("GFL99", "PLA")
    assert profile_for("PLA-CF") == ("GFL98", "PLA-CF")
    assert profile_for("PETG HF") == ("GFG96", "PETG")
    assert profile_for("PA-CF") == ("GFN98", "PA-CF")
    assert profile_for("TPU 95A") == ("GFU99", "TPU")
    assert profile_for("Wood") is None


async def test_slots(hass: HomeAssistant) -> None:
    printer = add_from_fixture(hass, "bambu_p1s.json")
    await setup_respool(hass)
    slots = {s["slot_id"]: s for s in manager(hass).public_slots()}
    assert set(slots) == {
        sid(printer, "ams", 0, 0),
        sid(printer, "ams", 0, 1),
        sid(printer, "ams", 0, 2),
        sid(printer, "ams", 0, 3),
        sid(printer, "ams", 128, 0),
        sid(printer, "ext", 0, 0),
    }
    tray1 = slots[sid(printer, "ams", 0, 0)]
    assert tray1["printer"] == "P1S_01P00A000000001"
    assert tray1["label"] == "AMS 1 · Slot 1"
    assert tray1["loaded"] is True
    assert tray1["material"] == "PLA"
    assert tray1["color_hex"] == "#FFFFFF"
    assert tray1["reported_remaining_pct"] == 63
    assert tray1["printer_key"] == {
        "bambu_tray_uuid": TRAY1_UUID,
        "bambu_tag_uid": "A1B2C3D4E5F60708",
    }
    assert tray1["can_write"] is False
    assert tray1["write_note"] == "Needs LAN Mode with Developer Mode on this printer."
    # Third-party reel: zeroed RFID ids are not keys, remain is off.
    tray3 = slots[sid(printer, "ams", 0, 2)]
    assert tray3["printer_key"] == {}
    assert tray3["reported_remaining_pct"] is None
    tray4 = slots[sid(printer, "ams", 0, 3)]
    assert tray4["loaded"] is False
    assert tray4["material"] is None
    assert slots[sid(printer, "ams", 128, 0)]["label"] == "AMS HT 1 · Slot 1"
    ext = slots[sid(printer, "ext", 0, 0)]
    assert ext["label"] == "External spool"
    assert ext["material"] == "PLA"
    # Unavailable trays are unknown, not empty.
    hass.states.async_set(printer.entities["ams1_tray1"], "unavailable", {})
    await hass.async_block_till_done()
    assert {s["slot_id"]: s for s in manager(hass).public_slots()}[sid(printer, "ams", 0, 0)][
        "loaded"
    ] is None


async def test_adopt_by_tray_uuid(hass: HomeAssistant) -> None:
    printer = add_from_fixture(hass, "bambu_p1s.json")
    await setup_respool(hass)
    await apply(hass, {"type": "upsert", "spool": bambu_spool()})
    assert manager(hass).registry.public(SPOOL_ID)["slot"]["slot_id"] == sid(printer, "ams", 0, 0)
    # Swapped for another reel: unbound.
    set_state(hass, printer.entities["ams1_tray1"], "Bambu PLA Basic", tray_uuid="F" * 32)
    await hass.async_block_till_done()
    assert manager(hass).registry.public(SPOOL_ID)["slot"] is None


async def test_write_needs_developer_mode(hass: HomeAssistant) -> None:
    printer = add_from_fixture(hass, "bambu_p1s.json")
    calls = async_mock_service(hass, "bambu_lab", "set_filament")
    await setup_respool(hass)
    target = sid(printer, "ams", 0, 2)
    results = await apply(
        hass,
        {
            "type": "upsert",
            "spool": spool_record(
                aliases={}, material="PETG", color_hex="#2E7D32", nozzle_min_c=230
            ),
        },
        {"type": "assign", "id": SPOOL_ID, "slot_id": target},
    )
    assert results[1]["write"]["skipped"] is True
    assert calls == []

    set_state(hass, printer.entities["developer_lan_mode"], "on")
    await hass.async_block_till_done()
    results = await apply(hass, {"type": "assign", "id": SPOOL_ID, "slot_id": target})
    assert results[0]["write"]["ok"] is True
    assert calls[0].data == {
        "entity_id": printer.entities["ams1_tray3"],
        "tray_info_idx": "GFG99",
        "tray_color": "2E7D32FF",
        "tray_type": "PETG",
        "nozzle_temp_min": 230,
        "nozzle_temp_max": 260,
    }
    results = await apply(
        hass,
        {"type": "upsert", "spool": {"id": SPOOL_ID, "material": "Wood"}},
        {"type": "assign", "id": SPOOL_ID, "slot_id": target},
    )
    assert "No generic Bambu profile" in results[1]["write"]["error"]
    results = await apply(
        hass,
        {"type": "upsert", "spool": {"id": SPOOL_ID, "material": "PLA", "color_hex": None}},
        {"type": "assign", "id": SPOOL_ID, "slot_id": target},
    )
    assert "no colour" in results[1]["write"]["error"]
    hass.services.async_remove("bambu_lab", "set_filament")
    assert manager(hass).public_slots()[0]["can_write"] is False


async def test_print_weight_job_charges_trays(hass: HomeAssistant) -> None:
    printer = add_from_fixture(hass, "bambu_p1s.json")
    await setup_respool(hass)
    await apply(
        hass,
        {"type": "upsert", "spool": bambu_spool()},
        {"type": "upsert", "spool": spool_record(id=SPOOL_ID_2, aliases={})},
        {"type": "assign", "id": SPOOL_ID_2, "slot_id": sid(printer, "ext", 0, 0)},
    )
    status = printer.entities["print_status"]
    weight = printer.entities["print_weight"]
    set_state(hass, status, "prepare")
    set_state(hass, weight, "20.5", **{"AMS 1 Tray 1": 12.5, "AMS 1 Tray 3": 8.0})
    set_state(hass, printer.entities["print_progress"], "50")
    # Remain drops during a job with print weights are not charged twice.
    set_state(hass, printer.entities["ams1_tray1"], "Bambu PLA Basic", remain=60)
    set_state(hass, status, "running")
    set_state(hass, status, "finish")
    await hass.async_block_till_done()
    assert manager(hass).registry.public(SPOOL_ID)["consumed_g"] == 12.5

    # A failed print charges by progress.
    set_state(hass, status, "running")
    set_state(hass, printer.entities["print_progress"], "40")
    set_state(hass, status, "failed")
    await hass.async_block_till_done()
    assert manager(hass).registry.public(SPOOL_ID)["consumed_g"] == 17.5

    # An external-spool print.
    set_state(hass, status, "idle")
    set_state(hass, weight, "30", **{"External Spool": 30.0, "AMS 1 Tray 1": 0, "AMS 1 Tray 3": 0})
    set_state(hass, status, "running")
    set_state(hass, status, "offline")  # not an end
    set_state(hass, status, "finish")
    await hass.async_block_till_done()
    assert manager(hass).registry.public(SPOOL_ID_2)["consumed_g"] == 30.0

    # Remain drops outside a job are recalibrations here.
    set_state(hass, printer.entities["ams1_tray1"], "Bambu PLA Basic", remain=50)
    await hass.async_block_till_done()
    assert manager(hass).registry.public(SPOOL_ID)["consumed_g"] == 17.5


async def test_job_without_weights_uses_remain(hass: HomeAssistant) -> None:
    printer = add_from_fixture(hass, "bambu_p1s.json")
    await setup_respool(hass)
    await apply(hass, {"type": "upsert", "spool": bambu_spool()})
    set_state(hass, printer.entities["print_weight"], "0")
    set_state(hass, printer.entities["print_status"], "running")
    set_state(hass, printer.entities["ams1_tray1"], "Bambu PLA Basic", remain=61)
    set_state(hass, printer.entities["print_status"], "finish")
    await hass.async_block_till_done()
    assert manager(hass).registry.public(SPOOL_ID)["consumed_g"] == 20.0


async def test_remain_fallback_without_print_weight(hass: HomeAssistant) -> None:
    printer = add_from_fixture(hass, "bambu_p1s.json")
    er.async_get(hass).async_remove(printer.entities["print_weight"])
    await setup_respool(hass)
    await apply(hass, {"type": "upsert", "spool": bambu_spool()})
    tray = printer.entities["ams1_tray1"]
    set_state(hass, tray, "Bambu PLA Basic", remain=60)
    await hass.async_block_till_done()
    assert manager(hass).registry.public(SPOOL_ID)["consumed_g"] == 30.0
    # Increases, unknown (-1) and a different reel are not usage.
    set_state(hass, tray, "Bambu PLA Basic", remain=70)
    set_state(hass, tray, "Bambu PLA Basic", remain=-1)
    set_state(hass, tray, "Bambu PLA Basic", remain=50)
    await hass.async_block_till_done()
    assert manager(hass).registry.public(SPOOL_ID)["consumed_g"] == 30.0


@pytest.mark.parametrize(
    ("device_name", "expected"),
    [("X1C_SERIAL_AMS_3H", "ams_3h:0"), ("Some AMS", "ams:0")],
)
async def test_unusual_ams_names(hass: HomeAssistant, device_name: str, expected: str) -> None:
    from homeassistant.helpers import device_registry as dr

    printer = add_from_fixture(hass, "bambu_p1s.json")
    dr.async_get(hass).async_update_device(printer.devices["ams1"].id, name=device_name)
    await setup_respool(hass)
    slot_ids = [s["slot_id"] for s in manager(hass).public_slots()]
    assert any(f":{expected}:" in s for s in slot_ids)
