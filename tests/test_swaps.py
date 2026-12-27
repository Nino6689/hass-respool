"""Usage that arrives after a reel was swapped (swaps.py).

The case from home-assistant/architecture#1621: reel A prints, the printer
drops off before it reports the last grams, A is replaced by B, and the report
arrives once the printer is back. B must not be charged for it.
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, issue_registry as ir
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    async_capture_events,
    async_fire_time_changed,
    async_mock_service,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.respool import swaps
from custom_components.respool.const import DOMAIN, EVENT_UNASSIGNED

from . import test_custom, test_octoprint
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

A, B = SPOOL_ID, SPOOL_ID_2
SKU_A, SKU_B = "AHPLGY-106-A30001", "AHPLGY-106-B40002"
ISSUE_A = f"usage_unassigned_{A}"


class Clock:
    """The watch's clock, moved by hand."""

    now = 1000.0

    def monotonic(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(swaps, "time", SimpleNamespace(monotonic=clock.monotonic))
    return clock


def manager(hass: HomeAssistant):
    return hass.config_entries.async_loaded_entries(DOMAIN)[0].runtime_data


async def apply(hass: HomeAssistant, *ops: dict) -> list[dict]:
    results = await manager(hass).async_apply(list(ops), remember=False)
    await hass.async_block_till_done()
    assert all(r["ok"] for r in results), results
    return results


def used_g(hass: HomeAssistant) -> tuple[float, float]:
    """Return what has been charged to A and to B."""
    spools = manager(hass).registry.spools
    return tuple(round(spools[s].consumed_g, 2) if s in spools else 0.0 for s in (A, B))


async def states(hass: HomeAssistant, *changes: tuple) -> None:
    """Apply (entity id, state[, attributes]) changes in one go, as a coordinator does."""
    for entity_id, state, *attrs in changes:
        set_state(hass, entity_id, state, **(attrs[0] if attrs else {}))
    await hass.async_block_till_done()


async def settle(hass: HomeAssistant, seconds: float = 6) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=seconds))
    await hass.async_block_till_done()


async def reload(hass: HomeAssistant) -> None:
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()


async def two_reels(hass: HomeAssistant, slot_id: str) -> None:
    """Add A and B without any identity a printer could report, and put A in the slot."""
    plain = {"aliases": {}, "tag_uids": []}
    await apply(
        hass,
        {"type": "upsert", "spool": spool_record(**plain)},
        {"type": "upsert", "spool": spool_record(id=B, name="Red PLA", **plain)},
        assign(A, slot_id),
    )


def assign(spool_id: str, slot_id: str) -> dict:
    return {"type": "assign", "id": spool_id, "slot_id": slot_id}


# ------------------------------------------------------------- slot contract


async def contract(hass: HomeAssistant) -> tuple[str, str]:
    """Return (slot id, entity id) of a slot at 420 g with reel A in it."""
    printer = add_from_fixture(hass, "contract_acme_x1.json")
    entity_id = printer.entities["box_slot_1"]
    set_state(hass, entity_id, "PLA", tag_uid=None, filament_used_g=420.0)
    await setup_respool(hass)
    slot_id = f"contract:{printer.devices['box'].id}:slot:0:1"
    await two_reels(hass, slot_id)
    return slot_id, entity_id


async def test_late_report_leaves_the_new_reel_alone(hass: HomeAssistant, clock: Clock) -> None:
    slot_id, entity_id = await contract(hass)
    events = async_capture_events(hass, EVENT_UNASSIGNED)
    await states(hass, (entity_id, "PLA", {"filament_used_g": 430.0}))
    assert used_g(hass) == (10.0, 0.0)

    await states(hass, (entity_id, "unavailable"))
    await apply(hass, assign(B, slot_id))
    await states(hass, (entity_id, "PLA", {"filament_used_g": 442.0}))
    assert used_g(hass) == (10.0, 0.0)
    assert [e.data for e in events] == [
        {"slot_id": slot_id, "grams": 12.0, "source": "contract", "left_id": A}
    ]
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_A)
    assert issue is not None
    assert issue.translation_placeholders == {
        "grams": "12.0",
        "spool": "Blue PLA",
        "slot": "Acme X1 · Box 1 · Slot 1",
    }

    # The same report again, after another dropout and after a restart.
    await states(hass, (entity_id, "unavailable"))
    await states(hass, (entity_id, "PLA", {"filament_used_g": 442.0}))
    await reload(hass)
    await states(hass, (entity_id, "PLA", {"filament_used_g": 442.0, "remaining_pct": 50}))
    assert used_g(hass) == (10.0, 0.0)
    assert len(events) == 1

    # Once the printer has caught up, B is charged for its own prints.
    clock.now += swaps.SWAP_GRACE_SECONDS
    await states(hass, (entity_id, "PLA", {"filament_used_g": 450.0}))
    assert used_g(hass) == (10.0, 8.0)
    assert manager(hass).registry.swaps == {}


async def test_old_figure_first_then_the_late_report(hass: HomeAssistant, clock: Clock) -> None:
    """A printer that shows its old figure when it returns has not caught up yet."""
    slot_id, entity_id = await contract(hass)
    await states(hass, (entity_id, "unavailable"))
    await apply(hass, assign(B, slot_id))
    await states(hass, (entity_id, "PLA", {"filament_used_g": 420.0}))
    clock.now += 20
    await states(hass, (entity_id, "PLA", {"filament_used_g": 432.0}))
    assert used_g(hass) == (0.0, 0.0)


async def test_swap_and_late_report_across_a_restart(hass: HomeAssistant) -> None:
    slot_id, entity_id = await contract(hass)
    await states(hass, (entity_id, "unavailable"))
    await apply(hass, assign(B, slot_id))
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert await hass.config_entries.async_unload(entry.entry_id)
    await states(hass, (entity_id, "PLA", {"filament_used_g": 432.0}))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert used_g(hass) == (0.0, 0.0)


async def test_restart_before_the_late_report(hass: HomeAssistant) -> None:
    """The printer is back with its old figure when ReSpool restarts; the report follows."""
    slot_id, entity_id = await contract(hass)
    await states(hass, (entity_id, "unavailable"))
    await apply(hass, assign(B, slot_id))
    await states(hass, (entity_id, "PLA", {"filament_used_g": 420.0}))
    await reload(hass)
    await states(hass, (entity_id, "PLA", {"filament_used_g": 432.0}))
    assert used_g(hass) == (0.0, 0.0)


async def test_an_old_swap_is_forgotten(hass: HomeAssistant, clock: Clock) -> None:
    """A swap long settled does not hold back usage found after a restart."""
    slot_id, entity_id = await contract(hass)
    await states(hass, (entity_id, "unavailable"))
    await apply(hass, assign(B, slot_id))
    await states(hass, (entity_id, "PLA", {"filament_used_g": 420.0}))
    assert manager(hass).registry.swaps == {slot_id: A}
    clock.now += swaps.SWAP_GRACE_SECONDS
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert await hass.config_entries.async_unload(entry.entry_id)
    await states(hass, (entity_id, "PLA", {"filament_used_g": 425.0}))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert used_g(hass) == (0.0, 5.0)


async def test_no_swap_no_change(hass: HomeAssistant) -> None:
    """The same reel after a dropout, or a swap with the printer there, is charged as ever."""
    slot_id, entity_id = await contract(hass)
    events = async_capture_events(hass, EVENT_UNASSIGNED)
    await states(hass, (entity_id, "unavailable"))
    await states(hass, (entity_id, "PLA", {"filament_used_g": 432.0}))
    assert used_g(hass) == (12.0, 0.0)
    # Taken out and put back while the printer is off: still its own usage.
    await states(hass, (entity_id, "unavailable"))
    await apply(hass, assign(B, slot_id), assign(A, slot_id))
    await states(hass, (entity_id, "PLA", {"filament_used_g": 433.0}))
    assert used_g(hass) == (13.0, 0.0)
    assert events == []


async def test_swap_with_the_printer_there(hass: HomeAssistant) -> None:
    slot_id, entity_id = await contract(hass)
    await apply(hass, assign(B, slot_id))
    await states(hass, (entity_id, "PLA", {"filament_used_g": 427.0}))
    assert used_g(hass) == (0.0, 7.0)


@pytest.mark.parametrize("op", ["unassign", "archive", "delete"])
async def test_reel_gone_and_nothing_put_in(hass: HomeAssistant, op: str) -> None:
    slot_id, entity_id = await contract(hass)
    events = async_capture_events(hass, EVENT_UNASSIGNED)
    await states(hass, (entity_id, "unavailable"))
    await apply(hass, {"type": op, "id": A}, assign(B, slot_id))
    await states(hass, (entity_id, "PLA", {"filament_used_g": 432.0}))
    assert used_g(hass) == (0.0, 0.0)
    assert events[0].data["left_id"] == A
    # Nobody left to weigh once the reel's record is deleted.
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_A)
    assert (issue is None) == (op == "delete")


async def test_swap_the_printer_reports_on_its_return(hass: HomeAssistant) -> None:
    """Another tag and more grams in one update: nothing says whose they are."""
    slot_id, entity_id = await contract(hass)
    await apply(
        hass,
        {"type": "upsert", "spool": spool_record(aliases={"sku": SKU_A})},
        {"type": "upsert", "spool": spool_record(id=B, aliases={"sku": SKU_B})},
    )
    events = async_capture_events(hass, EVENT_UNASSIGNED)
    await states(hass, (entity_id, "unavailable"))
    await states(hass, (entity_id, "PLA", {"sku": SKU_B, "filament_used_g": 432.0}))
    assert used_g(hass) == (0.0, 0.0)
    assert events[0].data["left_id"] == A
    assert manager(hass).registry.spools[B].slot_id == slot_id


async def test_notice_adds_up_and_clears(hass: HomeAssistant) -> None:
    slot_id, entity_id = await contract(hass)
    await states(hass, (entity_id, "unavailable"))
    await apply(hass, assign(B, slot_id))
    issues = ir.async_get(hass)
    # Less than the notice can show is not worth one.
    await states(hass, (entity_id, "PLA", {"filament_used_g": 420.02}))
    assert issues.async_get_issue(DOMAIN, ISSUE_A) is None
    await states(hass, (entity_id, "PLA", {"filament_used_g": 425.02}))
    await states(hass, (entity_id, "PLA", {"filament_used_g": 432.02}))
    assert issues.async_get_issue(DOMAIN, ISSUE_A).translation_placeholders["grams"] == "12.0"
    # Weighing the reel settles it; an older reading that is ignored does not.
    old = (dt_util.utcnow() - timedelta(days=1)).isoformat()
    await apply(hass, {"type": "measure", "id": A, "measured_g": 700, "measured_at": None})
    assert issues.async_get_issue(DOMAIN, ISSUE_A) is None
    await states(hass, (entity_id, "PLA", {"filament_used_g": 433.02}))
    assert issues.async_get_issue(DOMAIN, ISSUE_A).translation_placeholders["grams"] == "1.0"
    await apply(hass, {"type": "measure", "id": A, "measured_g": 900, "measured_at": old})
    assert issues.async_get_issue(DOMAIN, ISSUE_A) is not None
    await apply(hass, {"type": "consume", "id": A, "grams": 1.0, "source": "app"})
    assert issues.async_get_issue(DOMAIN, ISSUE_A) is None


async def test_an_adapter_that_fails_counts_as_live(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    slot_id, entity_id = await contract(hass)
    adapter = manager(hass).adapters["contract"]
    monkeypatch.setattr(adapter, "usage_live", lambda _slot_id: 1 / 0)
    await apply(hass, assign(B, slot_id))
    await states(hass, (entity_id, "PLA", {"filament_used_g": 427.0}))
    assert used_g(hass) == (0.0, 7.0)
    assert "failed to say if" in caplog.text


# ------------------------------------------------------------------ Anycubic


async def ace(hass: HomeAssistant, *, online: bool = True) -> tuple[FakePrinter, str]:
    """An ACE slot at 50 g with reel A; `online`: with the sensors that say what is reachable."""
    printer = add_anycubic(hass, with_used=True)
    async_mock_service(hass, "number", "set_value")
    if online:
        for domain, key, state, device in (
            ("binary_sensor", "printer_online", "on", None),
            ("sensor", "ace_spools", "active", printer.devices["ace"]),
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
            )
    set_state(hass, printer.entities["ace_slot_1"], "PLA", sku=None)
    set_state(hass, printer.entities["ace_slot_1_filament_used"], "50")
    await setup_respool(hass)
    slot_id = f"anycubic:{printer.printer_device.id}:ace:0:0"
    await two_reels(hass, slot_id)
    return printer, slot_id


async def test_anycubic_offline_in_the_cloud(hass: HomeAssistant, clock: Clock) -> None:
    """In the cloud the figures stay as they were while the printer is offline."""
    printer, slot_id = await ace(hass)
    online, used = printer.entities["printer_online"], printer.entities["ace_slot_1_filament_used"]
    await states(hass, (online, "off"))
    await apply(hass, assign(B, slot_id))
    await states(hass, (online, "on"))
    clock.now += 45
    await states(hass, (used, "62"))
    assert used_g(hass) == (0.0, 0.0)
    clock.now += swaps.SWAP_GRACE_SECONDS
    await states(hass, (used, "70"))
    assert used_g(hass) == (0.0, 8.0)


@pytest.mark.parametrize("online", [True, False])
async def test_anycubic_lost_altogether(hass: HomeAssistant, online: bool) -> None:
    printer, slot_id = await ace(hass, online=online)
    keys = ["ace_slot_1", "ace_slot_1_filament_used"]
    keys += ["printer_online", "ace_spools"] if online else []
    await states(hass, *((printer.entities[key], "unavailable") for key in keys))
    # Same reel: what it used meanwhile is its own.
    back = [(printer.entities["ace_slot_1"], "PLA")]
    if online:
        back.append((printer.entities["printer_online"], "on"))
        back.append((printer.entities["ace_spools"], "active"))
    await states(hass, *back, (printer.entities["ace_slot_1_filament_used"], "55"))
    assert used_g(hass) == (5.0, 0.0)
    # Another reel: nobody's.
    await states(hass, *((printer.entities[key], "unavailable") for key in keys))
    await apply(hass, assign(B, slot_id))
    await states(hass, *back, (printer.entities["ace_slot_1_filament_used"], "67"))
    assert used_g(hass) == (5.0, 0.0)


@pytest.mark.parametrize("swapped", [False, True])
@pytest.mark.parametrize("figure_first", [False, True])
async def test_anycubic_ace_away_while_the_printer_is_on(
    hass: HomeAssistant, clock: Clock, swapped: bool, figure_first: bool
) -> None:
    """The ACE drops off by itself, as a Kobra S1's did for 35 s: its slots are not empty."""
    printer, slot_id = await ace(hass)
    events = async_capture_events(hass, EVENT_UNASSIGNED)
    unit = printer.entities["ace_spools"]
    slot, used = printer.entities["ace_slot_1"], printer.entities["ace_slot_1_filament_used"]
    await states(hass, (unit, "inactive"), (slot, "unavailable"), (used, "unavailable"))
    if swapped:
        await apply(hass, assign(B, slot_id))
    clock.now += 35
    back = [(unit, "active"), (slot, "PLA"), (used, "62")]
    await states(hass, *(reversed(back) if figure_first else back))
    assert used_g(hass) == ((0.0, 0.0) if swapped else (12.0, 0.0))
    assert [e.data["grams"] for e in events] == ([12.0] if swapped else [])


async def test_anycubic_second_ace_away(hass: HomeAssistant, clock: Clock) -> None:
    """Each ACE speaks for its own slots."""
    printer, _ = await ace(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=printer.config_entry.entry_id,
        identifiers={("anycubic_cloud", "aa:bb-ace2")},
        via_device_id=printer.printer_device.id,
    )
    for key, state in (
        ("secondary_ace_spools", "active"),
        ("ace_slot_5", "PLA"),
        ("ace_slot_5_filament_used", "80"),
    ):
        add_entity(
            hass,
            printer,
            domain="sensor",
            platform="anycubic_cloud",
            unique_id=f"aa:bb-{key}",
            key=key,
            entity_id=f"sensor.anycubic_kobra_s1_{key}",
            state=state,
            device=device,
            translation_key=key,
        )
    await settle(hass)
    await apply(hass, assign(B, f"anycubic:{printer.printer_device.id}:ace:1:0"))
    unit, slot, used = (
        printer.entities[key]
        for key in ("secondary_ace_spools", "ace_slot_5", "ace_slot_5_filament_used")
    )
    await states(hass, (unit, "inactive"), (slot, "unavailable"), (used, "unavailable"))
    # The first ACE is still there, and so is the reel in the second.
    assert manager(hass).swaps.late(f"anycubic:{printer.printer_device.id}:ace:0:0") is False
    await states(hass, (unit, "active"), (slot, "PLA"), (used, "86"))
    assert used_g(hass) == (0.0, 6.0)


async def test_anycubic_ace_returns_long_after_the_printer(
    hass: HomeAssistant, clock: Clock
) -> None:
    """After a restart the printer can be there minutes before its ACE is."""
    printer, _ = await ace(hass)
    keys = ("printer_online", "ace_spools", "ace_slot_1", "ace_slot_1_filament_used")
    online, unit, slot, used = (printer.entities[key] for key in keys)
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert await hass.config_entries.async_unload(entry.entry_id)
    await states(hass, *((e, "unavailable") for e in (online, unit, slot, used)))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await states(hass, (online, "on"))
    clock.now += swaps.SWAP_GRACE_SECONDS + 33
    await states(hass, (unit, "active"), (slot, "PLA"), (used, "55"))
    assert used_g(hass) == (5.0, 0.0)


@pytest.mark.parametrize("assigned", ["before", "after"])
async def test_anycubic_known_reel_brings_its_own_total(hass: HomeAssistant, assigned: str) -> None:
    """The counter belongs to the reel: a known one put in shows its total, not usage."""
    printer, slot_id = await ace(hass)
    events = async_capture_events(hass, EVENT_UNASSIGNED)
    slot, used = printer.entities["ace_slot_1"], printer.entities["ace_slot_1_filament_used"]
    # A is taken out; an empty slot has no value while the printer is on.
    await states(hass, (slot, "unavailable"), (used, "unavailable"))
    if assigned == "before":
        await apply(hass, assign(B, slot_id))
    await states(hass, (slot, "PLA"), (used, "200"))
    if assigned == "after":
        await apply(hass, assign(B, slot_id))
    assert used_g(hass) == (0.0, 0.0)
    await states(hass, (used, "207"))
    assert used_g(hass) == (0.0, 7.0)
    assert events == []


@pytest.mark.parametrize("figure", ["filament_used", "filament_remaining"])
async def test_anycubic_tagged_reels_changed_in_one_update(
    hass: HomeAssistant, figure: str
) -> None:
    """Even when the empty slot was never seen, another SKU means another reel's figure."""
    printer = add_anycubic(hass, with_used=figure == "filament_used")
    async_mock_service(hass, "number", "set_value")
    await setup_respool(hass)
    await apply(
        hass,
        {"type": "upsert", "spool": spool_record(aliases={"anycubic_sku": SKU_A})},
        {"type": "upsert", "spool": spool_record(id=B, aliases={"anycubic_sku": SKU_B})},
    )
    slot, entity_id = printer.entities["ace_slot_1"], printer.entities[f"ace_slot_1_{figure}"]
    first, second, third = ("20", "130", "135") if "used" in figure else ("900", "300", "295")
    await states(hass, (entity_id, first))
    before = used_g(hass)
    await states(hass, (slot, "PLA", {"sku": SKU_B}), (entity_id, second))
    assert used_g(hass) == before
    await states(hass, (entity_id, third))
    assert used_g(hass) == (before[0], 5.0)


# ------------------------------------------ prints charged when they end


async def test_moonraker_splits_what_it_saw(hass: HomeAssistant, clock: Clock) -> None:
    """What was read before the dropout is A's; after it, nobody's; then B's."""
    printer = add_from_fixture(hass, "moonraker_voron.json")
    await setup_respool(hass)
    slot_id = f"moonraker:{printer.printer_device.id}:active:0:0"
    await two_reels(hass, slot_id)
    events = async_capture_events(hass, EVENT_UNASSIGNED)
    state, used = printer.entities["print_state"], printer.entities["filament_used"]
    metre = 2.98  # grams of 1.75 mm PLA
    await states(hass, (state, "printing"))
    await states(hass, (used, "10"))
    await states(hass, (state, "unavailable"), (used, "unavailable"))
    await apply(hass, assign(B, slot_id))
    assert used_g(hass) == (pytest.approx(10 * metre, abs=0.1), 0.0)
    await states(hass, (state, "printing"), (used, "14"))
    clock.now += swaps.SWAP_GRACE_SECONDS
    await states(hass, (used, "20"))
    await states(hass, (state, "complete"))
    await settle(hass)
    assert used_g(hass) == (
        pytest.approx(10 * metre, abs=0.1),
        pytest.approx(6 * metre, abs=0.1),
    )
    assert [e.data["grams"] for e in events] == [pytest.approx(4 * metre, abs=0.1)]


async def test_moonraker_swap_during_a_print_it_can_see(hass: HomeAssistant) -> None:
    """Unchanged: the spool assigned when a print ends is charged all of it."""
    printer = add_from_fixture(hass, "moonraker_voron.json")
    await setup_respool(hass)
    slot_id = f"moonraker:{printer.printer_device.id}:active:0:0"
    await two_reels(hass, slot_id)
    state, used = printer.entities["print_state"], printer.entities["filament_used"]
    await states(hass, (state, "printing"))
    await states(hass, (used, "10"))
    await apply(hass, assign(B, slot_id))
    await states(hass, (used, "20"))
    await states(hass, (state, "complete"))
    await settle(hass)
    assert used_g(hass) == (0.0, pytest.approx(59.7, abs=0.2))


async def test_octoprint_ended_out_of_sight(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    printer = test_octoprint.add_octoprint(hass)
    await setup_respool(hass)
    slot_id = test_octoprint.active(printer)
    await two_reels(hass, slot_id)
    state = printer.entities["state"]
    test_octoprint.answer(aioclient_mock, test_octoprint.job(4000, 50))
    await states(hass, (state, "printing"))
    await states(hass, (state, "unavailable"))
    await apply(hass, assign(B, slot_id))
    test_octoprint.answer(aioclient_mock, test_octoprint.job(4000, 100, "Operational"))
    await states(hass, (state, "operational"))
    await settle(hass)
    assert used_g(hass) == (pytest.approx(5.97, abs=0.05), 0.0)


async def test_custom_slot(hass: HomeAssistant) -> None:
    await setup_respool(hass)
    used = test_custom.USED
    hass.states.async_set(used, "100", {"unit_of_measurement": "g"})
    subentry_id = await test_custom.add_slot(hass, name="Ender 3", used_entity=used)
    slot_id = f"custom:{subentry_id}:active:0:0"
    await two_reels(hass, slot_id)
    await states(hass, (used, "unavailable"))
    await apply(hass, assign(B, slot_id))
    await states(hass, (used, "112"))
    assert used_g(hass) == (0.0, 0.0)


@pytest.mark.parametrize("offline", ["unavailable", "offline"])
@pytest.mark.parametrize("weights", [True, False])
async def test_bambu_ended_out_of_sight(hass: HomeAssistant, offline: str, weights: bool) -> None:
    printer = add_from_fixture(hass, "bambu_p1s.json")
    tray = printer.entities["ams1_tray1"]
    set_state(hass, tray, "Bambu PLA Basic", tray_uuid="0" * 32, tag_uid="0" * 16)
    await setup_respool(hass)
    slot_id = f"bambu:{printer.printer_device.id}:ams:0:0"
    await two_reels(hass, slot_id)
    events = async_capture_events(hass, EVENT_UNASSIGNED)
    status, weight = printer.entities["print_status"], printer.entities["print_weight"]

    async def start(grams: float) -> None:
        await states(hass, (weight, str(grams), {"AMS 1 Tray 1": grams if weights else 0}))
        await states(hass, (status, "running"))

    await start(250.0)
    remain = hass.states.get(tray).attributes["remain"]
    await states(hass, (tray, "Bambu PLA Basic", {"remain": remain - 10}))
    await states(hass, (status, offline))
    await apply(hass, assign(B, slot_id))
    await states(hass, (status, "finish"))
    assert used_g(hass) == (0.0, 0.0)
    grams = 250.0 if weights else 100.0
    assert [e.data["grams"] for e in events] == [grams]
    # The next print is B's.
    await start(30.0)
    await states(hass, (tray, "Bambu PLA Basic", {"remain": remain - 13}))
    await states(hass, (status, "finish"))
    assert used_g(hass) == (0.0, 30.0)


async def test_bambu_swap_with_no_print_open(hass: HomeAssistant) -> None:
    """Off for the night, another reel, a print straight after switching on."""
    printer = add_from_fixture(hass, "bambu_p1s.json")
    set_state(hass, printer.entities["ams1_tray1"], "PLA", tray_uuid="0" * 32, tag_uid="0" * 16)
    await setup_respool(hass)
    slot_id = f"bambu:{printer.printer_device.id}:ams:0:0"
    await two_reels(hass, slot_id)
    status, weight = printer.entities["print_status"], printer.entities["print_weight"]
    await states(hass, (status, "unavailable"))
    await apply(hass, assign(B, slot_id))
    await states(hass, (weight, "30", {"AMS 1 Tray 1": 30.0}), (status, "running"))
    await states(hass, (status, "finish"))
    assert used_g(hass) == (0.0, 30.0)


async def elegoo_task(hass: HomeAssistant, printer: FakePrinter, grams: float, task: str) -> None:
    attrs = {"task_id": task, "usage": "whole_print"}
    await states(hass, (printer.entities["a1_grams"], str(grams), attrs))
    await settle(hass)


async def test_elegoo_ended_out_of_sight(hass: HomeAssistant) -> None:
    printer = add_from_fixture(hass, "elegoo_cc.json")
    await setup_respool(hass)
    slot_id = f"elegoo:{printer.printer_device.id}:canvas:0:2"
    await two_reels(hass, slot_id)
    events = async_capture_events(hass, EVENT_UNASSIGNED)
    status, tray = printer.entities["print_status"], printer.entities["active_tray"]
    await states(hass, (status, "idle"))
    await states(hass, (status, "printing"))
    await states(hass, (tray, "02"))
    await states(hass, (status, "unavailable"))
    await apply(hass, assign(B, slot_id))
    await states(hass, (status, "complete"))
    await elegoo_task(hass, printer, 15.0, "task-1")
    assert used_g(hass) == (0.0, 0.0)
    assert [e.data["grams"] for e in events] == [15.0]
    # The next print is B's. Then A goes back in with the printer off and no print open:
    # the print after that is A's.
    for task in ("task-2", "task-3"):
        await states(hass, (tray, "unknown"))
        await states(hass, (status, "printing"))
        await states(hass, (tray, "02"))
        await states(hass, (status, "complete"))
        await elegoo_task(hass, printer, 5.0, task)
        if task == "task-2":
            assert used_g(hass) == (0.0, 5.0)
            await states(hass, (status, "unavailable"))
            await apply(hass, assign(A, slot_id))
            await states(hass, (status, "idle"))
    assert used_g(hass) == (5.0, 5.0)
    assert len(events) == 1
