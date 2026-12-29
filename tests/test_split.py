"""A reel swapped in the middle of a print: each reel is charged what it fed (shares.py)."""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import async_capture_events
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.respool import swaps
from custom_components.respool.const import EVENT_UNASSIGNED

from . import test_custom, test_octoprint
from .helpers import (
    FakePrinter,
    add_entity,
    add_from_fixture,
    set_state,
    setup_respool,
    spool_record,
)
from .test_swaps import (
    SKU_A,
    SKU_B,
    A,
    B,
    Clock,
    ace,
    apply,
    assign,
    clock,  # noqa: F401 - a fixture
    elegoo_task,
    manager,
    reload,
    settle,
    states,
    two_reels,
    used_g,
)

METRE = 2.982  # grams of 1.75 mm PLA


# ------------------------------------------------ printers with a running figure


async def test_moonraker_length(hass: HomeAssistant) -> None:
    printer = add_from_fixture(hass, "moonraker_voron.json")
    await setup_respool(hass)
    slot_id = f"moonraker:{printer.printer_device.id}:active:0:0"
    await two_reels(hass, slot_id)
    state, used = printer.entities["print_state"], printer.entities["filament_used"]
    await states(hass, (state, "printing"))
    await states(hass, (used, "10"))
    await states(hass, (state, "paused"))
    await apply(hass, assign(B, slot_id))
    assert used_g(hass) == (pytest.approx(10 * METRE, abs=0.1), 0.0)
    await states(hass, (state, "printing"), (used, "25"))
    await states(hass, (state, "complete"))
    await settle(hass)
    assert used_g(hass) == (
        pytest.approx(10 * METRE, abs=0.1),
        pytest.approx(15 * METRE, abs=0.1),
    )


async def test_octoprint_estimate(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    printer = test_octoprint.add_octoprint(hass)
    await setup_respool(hass, subentries=[test_octoprint.connection(printer)])
    slot_id = test_octoprint.active(printer)
    await two_reels(hass, slot_id)
    state = printer.entities["state"]
    test_octoprint.answer(aioclient_mock, test_octoprint.job(4000, 25))
    await states(hass, (state, "printing"))
    await apply(hass, assign(B, slot_id))
    test_octoprint.answer(aioclient_mock, test_octoprint.job(4000, 100, "Operational"))
    await states(hass, (state, "operational"))
    await settle(hass)
    assert used_g(hass) == (
        pytest.approx(1 * METRE, abs=0.05),
        pytest.approx(3 * METRE, abs=0.05),
    )


async def test_custom_slot_with_a_printing_entity(hass: HomeAssistant) -> None:
    await setup_respool(hass)
    used, printing = test_custom.USED, "binary_sensor.printing"
    hass.states.async_set(used, "100", {"unit_of_measurement": "g"})
    hass.states.async_set(printing, "on")
    subentry_id = await test_custom.add_slot(
        hass, name="Ender 3", used_entity=used, printing_entity=printing
    )
    slot_id = f"custom:{subentry_id}:active:0:0"
    await two_reels(hass, slot_id)
    await states(hass, (used, "112"))
    await apply(hass, assign(B, slot_id))
    await states(hass, (used, "130"))
    await states(hass, (printing, "off"))
    await settle(hass)
    assert used_g(hass) == (12.0, 18.0)


# ---------------------------------------------------------------- Anycubic


async def ace_print(hass: HomeAssistant, *, length: bool = True) -> tuple[FakePrinter, str]:
    """An ACE slot at 50 g with reel A, and the sensors that follow a print."""
    printer, slot_id = await ace(hass)
    for domain, key, state, device in (
        ("binary_sensor", "job_in_progress", "off", None),
        ("sensor", "job_filament_used", "41251", None),
        ("sensor", "ace_loaded_slot", "unavailable", printer.devices["ace"]),
    ):
        add_entity(
            hass,
            printer,
            domain=domain,
            platform="anycubic_cloud",
            unique_id=f"aa:bb-{key}",
            key=key,
            entity_id=f"{domain}.anycubic_kobra_s1_{key}",
            state=state,
            device=device,
            translation_key=key,
            disabled=key == "job_filament_used" and not length,
        )
    await settle(hass)
    return printer, slot_id


async def job(hass: HomeAssistant, printer: FakePrinter, **changes: str) -> None:
    """Write sensors by short name, in the order given and in one update."""
    names = {
        "on": "job_in_progress",
        "mm": "job_filament_used",
        "feeds": "ace_loaded_slot",
        "used": "ace_slot_1_filament_used",
        "slot": "ace_slot_1",
        "used2": "ace_slot_2_filament_used",
        "online": "printer_online",
        "unit": "ace_spools",
    }
    await states(hass, *((printer.entities[names[k]], v) for k, v in changes.items()))


async def begin(hass: HomeAssistant, printer: FakePrinter) -> None:
    """Start a print, as a Kobra S1 did on 23 December 2026."""
    await job(hass, printer, mm="unavailable")
    await job(hass, printer, on="on", mm="0")
    await job(hass, printer, feeds="1")
    await job(hass, printer, mm="108")


@pytest.mark.parametrize("length_first", [True, False])
async def test_anycubic(hass: HomeAssistant, length_first: bool) -> None:
    printer, slot_id = await ace_print(hass)
    events = async_capture_events(hass, EVENT_UNASSIGNED)
    await begin(hass, printer)
    await job(hass, printer, mm="400")
    await apply(hass, assign(B, slot_id))
    await job(hass, printer, mm="1364")
    # The last length can come before or after the grams it belongs to.
    end = {"mm": "1600", "used": "58"} if length_first else {"used": "58", "mm": "1600"}
    await job(hass, printer, on="off", **end)
    assert used_g(hass) == (2.0, 6.0)
    # What is corrected afterwards changes nothing, and the next print is B's.
    await job(hass, printer, mm="1551")
    await begin(hass, printer)
    await job(hass, printer, on="off", mm="1000", used="61")
    assert used_g(hass) == (2.0, 9.0)
    assert events == []


async def test_anycubic_length_corrected_before_the_grams(hass: HomeAssistant) -> None:
    printer, slot_id = await ace_print(hass)
    await begin(hass, printer)
    await job(hass, printer, mm="400")
    await apply(hass, assign(B, slot_id))
    await job(hass, printer, mm="1000")
    await job(hass, printer, on="off", mm="950")
    await job(hass, printer, used="60")
    assert used_g(hass) == (4.0, 6.0)


@pytest.mark.parametrize("length", [True, False])
async def test_anycubic_print_that_reported_no_grams(hass: HomeAssistant, length: bool) -> None:
    """Its swap, and a slot seen empty in it, say nothing about the next print."""
    printer, slot_id = await ace_print(hass, length=length)
    await job(hass, printer, on="on")
    if length:
        await job(hass, printer, mm="300")
    await job(hass, printer, slot="unavailable", used="unavailable")
    await job(hass, printer, slot="PLA", used="50")
    await apply(hass, assign(B, slot_id))
    await job(hass, printer, slot="unavailable", used="unavailable")
    await job(hass, printer, slot="PLA", used="50")
    await job(hass, printer, on="off")
    await job(hass, printer, on="on")
    if length:
        await job(hass, printer, mm="0")
        await job(hass, printer, mm="600")
        await apply(hass, assign(A, slot_id))
        await job(hass, printer, mm="1000")
    await job(hass, printer, on="off", used="60")
    assert used_g(hass) == ((4.0, 6.0) if length else (0.0, 10.0))


@pytest.mark.parametrize("swapped_before", [True, False])
async def test_anycubic_print_begun_while_respool_is_not_running(
    hass: HomeAssistant, swapped_before: bool
) -> None:
    printer, slot_id = await ace_print(hass)
    await begin(hass, printer)
    if swapped_before:
        await apply(hass, assign(B, slot_id), assign(A, slot_id))
    await job(hass, printer, on="off", mm="1000", used="60")
    entry = hass.config_entries.async_entries("respool")[0]
    assert await hass.config_entries.async_unload(entry.entry_id)
    await begin(hass, printer)
    await job(hass, printer, mm="400")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await apply(hass, assign(B, slot_id))
    await job(hass, printer, on="off", mm="1000", used="70")
    assert used_g(hass) == (14.0, 6.0)


async def test_anycubic_print_made_while_respool_is_not_running(hass: HomeAssistant) -> None:
    """The last print was split; this one, never seen, is the present reel's."""
    printer, slot_id = await ace_print(hass)
    await begin(hass, printer)
    await job(hass, printer, mm="400")
    await apply(hass, assign(B, slot_id))
    await job(hass, printer, on="off", mm="1000", used="60")
    entry = hass.config_entries.async_entries("respool")[0]
    assert await hass.config_entries.async_unload(entry.entry_id)
    await job(hass, printer, used="80")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert used_g(hass) == (4.0, 26.0)


async def test_anycubic_three_reels_and_a_restart(hass: HomeAssistant) -> None:
    printer, slot_id = await ace_print(hass)
    await begin(hass, printer)
    await job(hass, printer, mm="200")
    await apply(hass, assign(B, slot_id))
    await reload(hass)
    await job(hass, printer, mm="500")
    await apply(hass, assign(A, slot_id))
    await job(hass, printer, on="off", mm="1000", used="60")
    assert used_g(hass) == (7.0, 3.0)


async def test_anycubic_print_ends_while_respool_is_not_running(hass: HomeAssistant) -> None:
    printer, slot_id = await ace_print(hass)
    await begin(hass, printer)
    await job(hass, printer, mm="250")
    await apply(hass, assign(B, slot_id))
    entry = hass.config_entries.async_entries("respool")[0]
    assert await hass.config_entries.async_unload(entry.entry_id)
    await job(hass, printer, on="off", mm="1000", used="60")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert used_g(hass) == (2.5, 7.5)


async def test_anycubic_counts_from_when_the_slot_ran_empty(hass: HomeAssistant) -> None:
    """The reel ran out at 300 mm; the new one was only assigned at 900."""
    printer, slot_id = await ace_print(hass)
    await begin(hass, printer)
    await job(hass, printer, mm="300")
    await job(hass, printer, slot="unavailable", used="unavailable")
    await job(hass, printer, slot="PLA", used="0")
    await job(hass, printer, mm="900")
    await apply(hass, assign(B, slot_id))
    await job(hass, printer, on="off", mm="1000", used="10")
    assert used_g(hass) == (3.0, 7.0)


async def test_anycubic_ace_away_is_not_an_empty_slot(hass: HomeAssistant, clock: Clock) -> None:  # noqa: F811
    printer, slot_id = await ace_print(hass)
    await begin(hass, printer)
    await job(hass, printer, mm="300")
    await job(hass, printer, slot="unavailable", used="unavailable", unit="inactive")
    await job(hass, printer, slot="PLA", used="50", unit="active")
    clock.now += swaps.SWAP_GRACE_SECONDS
    await job(hass, printer, mm="900")
    await apply(hass, assign(B, slot_id))
    await job(hass, printer, on="off", mm="1000", used="60")
    assert used_g(hass) == (9.0, 1.0)


async def test_anycubic_several_colours(hass: HomeAssistant) -> None:
    """Only what a slot fed counts for its reels, not how far the print had got."""
    printer, slot_id = await ace_print(hass)
    await apply(hass, assign(B, slot_id), assign(A, slot_id.replace("ace:0:0", "ace:0:1")))
    await begin(hass, printer)
    await job(hass, printer, mm="200")
    await job(hass, printer, feeds="2")
    await job(hass, printer, mm="1000")
    # Slot 2 has fed 800 mm and slot 1 200 mm when A moves from slot 2 to slot 1.
    await apply(hass, assign(A, slot_id))
    await job(hass, printer, feeds="1")
    await job(hass, printer, mm="1800")
    await job(hass, printer, on="off", mm="1800", used="60", used2="8")
    # Slot 1: 2 g by B, 8 g by A. Slot 2: 8 g by A.
    assert used_g(hass) == (16.0, 2.0)


async def test_anycubic_swap_with_the_printer_away(hass: HomeAssistant, clock: Clock) -> None:  # noqa: F811
    """What was fed out of sight is nobody's; before it is A's and after it B's."""
    printer, slot_id = await ace_print(hass)
    events = async_capture_events(hass, EVENT_UNASSIGNED)
    await begin(hass, printer)
    await job(hass, printer, mm="400")
    await job(hass, printer, online="off")
    await apply(hass, assign(B, slot_id))
    await job(hass, printer, online="on", mm="500")
    clock.now += swaps.SWAP_GRACE_SECONDS
    await job(hass, printer, mm="600")
    await job(hass, printer, on="off", mm="1000", used="60")
    assert used_g(hass) == (4.0, 4.0)
    assert [(e.data["grams"], e.data["left_id"]) for e in events] == [(2.0, A)]


async def test_anycubic_back_in_another_print(hass: HomeAssistant, clock: Clock) -> None:  # noqa: F811
    """The next print began out of sight as well: its unseen part is nobody's either."""
    printer, slot_id = await ace_print(hass)
    events = async_capture_events(hass, EVENT_UNASSIGNED)
    await begin(hass, printer)
    await job(hass, printer, mm="800")
    await job(hass, printer, online="off")
    await apply(hass, assign(B, slot_id))
    await job(hass, printer, online="on", mm="100")
    clock.now += swaps.SWAP_GRACE_SECONDS
    await job(hass, printer, mm="300")
    await job(hass, printer, on="off", mm="1000", used="60")
    assert used_g(hass) == (0.0, 7.0)
    assert [(e.data["grams"], e.data["left_id"]) for e in events] == [(3.0, A)]


async def test_anycubic_two_aces_that_both_say_they_feed(hass: HomeAssistant) -> None:
    """Then the length counts for every slot, as when neither says so."""
    printer, slot_id = await ace_print(hass)
    add_entity(
        hass,
        printer,
        domain="sensor",
        platform="anycubic_cloud",
        unique_id="aa:bb-secondary_ace_loaded_slot",
        key="feeds2",
        entity_id="sensor.anycubic_kobra_s1_secondary_ace_loaded_slot",
        state="2",
        device=printer.devices["ace"],
        translation_key="secondary_ace_loaded_slot",
    )
    await settle(hass)
    await begin(hass, printer)
    await job(hass, printer, feeds="3")
    await job(hass, printer, mm="500")
    await apply(hass, assign(B, slot_id))
    await job(hass, printer, on="off", mm="1000", used="60")
    assert used_g(hass) == (5.0, 5.0)


async def test_anycubic_same_reel_back_in(hass: HomeAssistant) -> None:
    printer, slot_id = await ace_print(hass)
    events = async_capture_events(hass, EVENT_UNASSIGNED)
    await begin(hass, printer)
    await job(hass, printer, online="off")
    await apply(hass, assign(B, slot_id), assign(A, slot_id))
    await job(hass, printer, online="on")
    await job(hass, printer, on="off", mm="1000", used="60")
    assert used_g(hass) == (10.0, 0.0)
    assert events == []


async def test_anycubic_without_the_length(hass: HomeAssistant) -> None:
    """Swapped during the print, but nothing says when: charge neither."""
    printer, slot_id = await ace_print(hass, length=False)
    events = async_capture_events(hass, EVENT_UNASSIGNED)
    await job(hass, printer, on="on")
    await apply(hass, assign(B, slot_id))
    await job(hass, printer, on="off", used="60")
    assert used_g(hass) == (0.0, 0.0)
    assert [(e.data["grams"], e.data["left_id"]) for e in events] == [(10.0, A)]


async def test_anycubic_swap_between_prints(hass: HomeAssistant) -> None:
    printer, slot_id = await ace_print(hass)
    await begin(hass, printer)
    await job(hass, printer, on="off", mm="1000", used="60")
    await apply(hass, assign(B, slot_id))
    # This one's length is first seen well into the print.
    await job(hass, printer, on="on")
    await job(hass, printer, mm="700")
    await job(hass, printer, on="off", mm="900", used="69")
    assert used_g(hass) == (10.0, 9.0)


async def test_anycubic_reel_weighed_before_the_print_ends(hass: HomeAssistant) -> None:
    """The scale already saw what A had fed: its share must not come off again."""
    printer, slot_id = await ace_print(hass)
    await begin(hass, printer)
    await job(hass, printer, mm="400")
    await apply(hass, assign(B, slot_id), {"type": "measure", "id": A, "measured_g": 700})
    await job(hass, printer, on="off", mm="1000", used="60")
    spools = manager(hass).registry.spools
    assert (spools[A].remaining_g, used_g(hass)[1]) == (700.0, 6.0)


@pytest.mark.parametrize("op", ["archive", "delete"])
async def test_anycubic_reel_used_up(hass: HomeAssistant, op: str) -> None:
    printer, slot_id = await ace_print(hass)
    await begin(hass, printer)
    await job(hass, printer, mm="400")
    await apply(hass, {"type": op, "id": A}, assign(B, slot_id))
    await job(hass, printer, on="off", mm="1000", used="60")
    assert used_g(hass) == (4.0 if op == "archive" else 0.0, 6.0)


# ------------------------------------------------------------------- Bambu


async def bambu(hass: HomeAssistant) -> tuple[FakePrinter, str]:
    printer = add_from_fixture(hass, "bambu_p1s.json")
    set_state(hass, printer.entities["ams1_tray1"], "PLA", tray_uuid="0" * 32, tag_uid="0" * 16)
    set_state(hass, printer.entities["print_progress"], "100")
    await setup_respool(hass)
    slot_id = f"bambu:{printer.printer_device.id}:ams:0:0"
    await two_reels(hass, slot_id)
    await states(hass, (printer.entities["print_weight"], "200", {"AMS 1 Tray 1": 200.0}))
    await states(hass, (printer.entities["print_status"], "running"))
    return printer, slot_id


@pytest.mark.parametrize(("end", "wanted"), [("finish", (60.0, 140.0)), ("failed", (60.0, 100.0))])
async def test_bambu(hass: HomeAssistant, end: str, wanted: tuple[float, float]) -> None:
    printer, slot_id = await bambu(hass)
    status, progress = printer.entities["print_status"], printer.entities["print_progress"]
    await states(hass, (progress, "30"))
    await states(hass, (status, "pause"))
    await apply(hass, assign(B, slot_id))
    await states(hass, (status, "running"))
    await states(hass, (progress, "80"))
    await states(hass, (status, end))
    assert used_g(hass) == wanted


async def test_bambu_swapped_before_anything_was_printed(hass: HomeAssistant) -> None:
    """The last print's 100 % is still showing when this one starts."""
    printer, slot_id = await bambu(hass)
    await apply(hass, assign(B, slot_id))
    await states(hass, (printer.entities["print_progress"], "50"))
    await states(hass, (printer.entities["print_status"], "finish"))
    assert used_g(hass) == (0.0, 200.0)


async def test_bambu_tray_that_had_not_fed_yet(hass: HomeAssistant) -> None:
    printer, slot_id = await bambu(hass)
    progress = printer.entities["print_progress"]
    first, second = printer.entities["ams1_tray1"], printer.entities["ams1_tray2"]
    await states(hass, (second, "PETG", {"active": True}))
    await states(hass, (progress, "40"))
    await apply(hass, assign(B, slot_id))
    await states(hass, (second, "PETG", {"active": False}), (first, "PLA", {"active": True}))
    await states(hass, (progress, "90"))
    await states(hass, (printer.entities["print_status"], "finish"))
    assert used_g(hass) == (0.0, 200.0)


async def bambu_by_remain(hass: HomeAssistant) -> tuple[FakePrinter, str]:
    """A print without grams per tray, after another one; both by A so far (50 g)."""
    printer, slot_id = await bambu(hass)
    status, tray = printer.entities["print_status"], printer.entities["ams1_tray1"]
    await states(hass, (status, "failed"))
    await states(hass, (printer.entities["print_weight"], "0", {"AMS 1 Tray 1": 0}))
    await states(hass, (tray, "PLA", {"remain": 90}), (status, "running"))
    await states(hass, (tray, "PLA", {"remain": 65}))
    await states(hass, (status, "finish"))
    await states(hass, (status, "running"))
    await states(hass, (tray, "PLA", {"remain": 60}))
    return printer, slot_id


async def test_bambu_by_remain(hass: HomeAssistant) -> None:
    """No grams per tray: the drops in remain, of each reel's own weight."""
    printer, slot_id = await bambu_by_remain(hass)
    before = used_g(hass)
    small = spool_record(id=B, full_g=500, aliases={}, tag_uids=[])
    await apply(hass, {"type": "upsert", "spool": small}, assign(B, slot_id))
    await states(hass, (printer.entities["ams1_tray1"], "PLA", {"remain": 56}))
    await states(hass, (printer.entities["print_status"], "finish"))
    assert used_g(hass) == (before[0] + 50.0, before[1] + 20.0)


async def test_bambu_by_remain_with_the_reel_deleted_out_of_sight(hass: HomeAssistant) -> None:
    """Its weight is gone with it: the unassigned grams go by the reel in the slot."""
    printer, slot_id = await bambu_by_remain(hass)
    events = async_capture_events(hass, EVENT_UNASSIGNED)
    status, tray = printer.entities["print_status"], printer.entities["ams1_tray1"]
    await states(hass, (status, "unavailable"))
    await apply(hass, {"type": "delete", "id": A}, assign(B, slot_id))
    await states(hass, (tray, "PLA", {"remain": 56}), (status, "finish"))
    assert [e.data["grams"] for e in events] == [40.0]
    assert manager(hass).registry.spools[B].consumed_g == 0.0


# ------------------------------------------------------------------ Elegoo


async def elegoo(hass: HomeAssistant, *, percent: bool = True) -> tuple[FakePrinter, str]:
    printer = add_from_fixture(hass, "elegoo_cc.json")
    if percent:
        add_entity(
            hass,
            printer,
            domain="sensor",
            platform="elegoo_printer",
            unique_id="MAINBOARD0001_percent_complete",
            key="percent",
            entity_id="sensor.elegoo_percent_complete",
            state="unknown",
        )
    await setup_respool(hass)
    slot_id = f"elegoo:{printer.printer_device.id}:canvas:0:2"
    await two_reels(hass, slot_id)
    await states(hass, (printer.entities["print_status"], "printing"))
    await states(hass, (printer.entities["active_tray"], "02"))
    return printer, slot_id


@pytest.mark.parametrize(
    ("usage", "wanted"), [("whole_print", (5.0, 15.0)), ("until_stop", (10.0, 10.0))]
)
async def test_elegoo(hass: HomeAssistant, usage: str, wanted: tuple[float, float]) -> None:
    printer, slot_id = await elegoo(hass)
    status, percent = printer.entities["print_status"], printer.entities["percent"]
    await states(hass, (percent, "25"))
    await apply(hass, assign(B, slot_id))
    await states(hass, (percent, "50"))
    await states(hass, (percent, "unknown"), (status, "complete"))
    grams = printer.entities["a1_grams"]
    await states(hass, (grams, "20", {"task_id": "t1", "usage": usage}))
    await settle(hass)
    assert used_g(hass) == wanted
    # The next print starts out of sight and is all B's.
    tray = printer.entities["active_tray"]
    await states(hass, (status, "unavailable"), (tray, "unknown"))
    await states(hass, (status, "printing"))
    await states(hass, (tray, "02"), (percent, "60"))
    await states(hass, (status, "complete"))
    await elegoo_task(hass, printer, 4.0, "t2")
    assert used_g(hass) == (wanted[0], wanted[1] + 4.0)


async def test_elegoo_tray_that_had_not_fed_yet(hass: HomeAssistant) -> None:
    printer, slot_id = await elegoo(hass)
    tray, percent = printer.entities["active_tray"], printer.entities["percent"]
    await states(hass, (tray, "01"))
    await states(hass, (percent, "40"))
    await apply(hass, assign(B, slot_id))
    await states(hass, (tray, "02"))
    await states(hass, (percent, "99"), (printer.entities["print_status"], "complete"))
    attrs = {"task_id": "t1", "usage": "whole_print"}
    await states(hass, *((printer.entities[f"a{n}_grams"], "10", attrs) for n in (2, 3)))
    await settle(hass)
    assert used_g(hass) == (0.0, 10.0)


async def test_elegoo_print_begun_out_of_sight(hass: HomeAssistant, clock: Clock) -> None:  # noqa: F811
    """Nothing says how far it got, but the swaps came before it."""
    printer, slot_id = await elegoo(hass, percent=False)
    status, tray = printer.entities["print_status"], printer.entities["active_tray"]
    other = slot_id[:-1] + "1"
    await apply(hass, assign(B, other), {"type": "unassign", "id": B})
    await states(hass, (status, "complete"))
    await elegoo_task(hass, printer, 20.0, "t1")
    assert used_g(hass) == (20.0, 0.0)
    await apply(hass, assign(A, other))
    for spool_id, task, wanted in ((A, "t2", (25.0, 0.0)), (B, "t3", (25.0, 5.0))):
        await apply(hass, assign(spool_id, other))
        await states(hass, (status, "unavailable"), (tray, "unknown"))
        await states(hass, (status, "printing"))
        await states(hass, (tray, "01"))
        await states(hass, (status, "complete"))
        await elegoo_task(hass, printer, 5.0, task)
        assert used_g(hass) == wanted
        clock.now += swaps.SWAP_GRACE_SECONDS


async def test_elegoo_without_a_percentage(hass: HomeAssistant) -> None:
    printer, slot_id = await elegoo(hass, percent=False)
    events = async_capture_events(hass, EVENT_UNASSIGNED)
    await apply(hass, assign(B, slot_id))
    await states(hass, (printer.entities["print_status"], "complete"))
    await elegoo_task(hass, printer, 20.0, "t1")
    assert used_g(hass) == (0.0, 0.0)
    assert [(e.data["grams"], e.data["left_id"]) for e in events] == [(20.0, A)]
    # Swapped with no print on: nothing to split.
    await apply(hass, assign(A, slot_id))
    await states(hass, (printer.entities["active_tray"], "unknown"))
    await states(hass, (printer.entities["print_status"], "printing"))
    await states(hass, (printer.entities["active_tray"], "02"))
    await states(hass, (printer.entities["print_status"], "complete"))
    await elegoo_task(hass, printer, 5.0, "t2")
    assert used_g(hass) == (5.0, 0.0)


# ------------------------------------------------------------------ general


async def test_reels_the_printer_recognises(hass: HomeAssistant) -> None:
    """With tags nobody has to assign anything: the split follows the reel."""
    printer, slot_id = await ace_print(hass)
    await apply(
        hass,
        {"type": "upsert", "spool": spool_record(aliases={"anycubic_sku": SKU_A})},
        {"type": "upsert", "spool": spool_record(id=B, aliases={"anycubic_sku": SKU_B})},
    )
    slot, used = printer.entities["ace_slot_1"], printer.entities["ace_slot_1_filament_used"]
    await states(hass, (slot, "PLA", {"sku": SKU_A}))
    await begin(hass, printer)
    await job(hass, printer, mm="300")
    await states(hass, (slot, "unavailable", {"sku": None}), (used, "unavailable"))
    # B comes with the 710 g the integration remembers for it.
    await states(hass, (slot, "PLA", {"sku": SKU_B}), (used, "710"))
    await job(hass, printer, on="off", mm="1000", used="720")
    assert used_g(hass) == (3.0, 7.0)
    assert manager(hass).registry.spools[B].slot_id == slot_id


async def test_an_adapter_that_fails_does_not_keep_the_reel(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _, slot_id = await ace_print(hass)
    monkeypatch.setattr(manager(hass).adapters["anycubic"], "reel_leaves", lambda *_: 1 / 0)
    await apply(hass, assign(B, slot_id))
    assert manager(hass).registry.spools[B].slot_id == slot_id
    assert "failed on a reel leaving" in caplog.text


async def test_the_share_is_dated_when_the_reel_left(hass: HomeAssistant) -> None:
    printer, slot_id = await ace_print(hass)
    await begin(hass, printer)
    await apply(hass, assign(B, slot_id))
    left = dt_util.utcnow()
    await job(hass, printer, on="off", mm="1000", used="60")
    usage = manager(hass).registry.spools[A].usage
    assert [dt_util.parse_datetime(u["at"]) <= left for u in usage] == [True]
