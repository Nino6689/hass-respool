"""Moonraker / Klipper adapter: one active spool per printer, charged per print."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.respool.adapters.common import mm_to_grams
from custom_components.respool.adapters.meter import SETTLE_SECONDS
from custom_components.respool.adapters.moonraker import (
    NOTE,
    NOTE_SPOOLMAN,
    MoonrakerAdapter,
    printing_state,
)
from custom_components.respool.const import DOMAIN, EVENT_CONSUMED

from .helpers import SPOOL_ID, FakePrinter, add_from_fixture, set_state, setup_respool, spool_record


def manager(hass: HomeAssistant):
    return hass.config_entries.async_loaded_entries(DOMAIN)[0].runtime_data


def active(printer: FakePrinter) -> str:
    return f"moonraker:{printer.printer_device.id}:active:0:0"


def consumed(hass: HomeAssistant) -> float:
    return round(manager(hass).registry.spools[SPOOL_ID].consumed_g, 3)


def grams(hass: HomeAssistant, metres: float) -> float:
    return round(mm_to_grams(metres * 1000, manager(hass).registry.spools[SPOOL_ID]), 3)


async def settle(hass: HomeAssistant) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=SETTLE_SECONDS + 1))
    await hass.async_block_till_done()


async def bound_voron(hass: HomeAssistant, **options) -> FakePrinter:
    printer = add_from_fixture(hass, "moonraker_voron.json")
    await setup_respool(hass, options or None)
    await manager(hass).async_apply(
        [
            {"type": "upsert", "spool": spool_record(aliases={})},
            {"type": "assign", "id": SPOOL_ID, "slot_id": active(printer)},
        ],
        remember=False,
    )
    await hass.async_block_till_done()
    return printer


async def run(hass: HomeAssistant, printer: FakePrinter, *steps: tuple[str, str]) -> None:
    for key, value in steps:
        set_state(hass, printer.entities[key], value)
        await hass.async_block_till_done()


def test_printing_state() -> None:
    assert printing_state("printing") is True
    assert printing_state("paused") is True
    for value in ("standby", "complete", "cancelled", "error"):
        assert printing_state(value) is False
    assert printing_state("startup") is None
    assert printing_state(None) is None


def test_classify_keys() -> None:
    adapter = MoonrakerAdapter.__new__(MoonrakerAdapter)

    def classify(unique_id: str, domain: str = "sensor", device_id: str | None = "dev"):
        entry = SimpleNamespace(
            domain=domain,
            unique_id=unique_id,
            platform="moonraker",
            config_entry_id="01JENTRY",
            device_id=device_id,
        )
        return adapter.classify(entry, None)

    assert classify("01JENTRY_filament_used") == (("printer", "dev"), "used")
    assert classify("01JENTRY_print_state") == (("printer", "dev"), "state")
    assert classify("01JENTRY_spool_id") == (("printer", "dev"), "spoolman")
    assert classify("OTHER_filament_used") == (("printer", "dev"), "used")
    # The job-history total ends in "_filament_used" too; it is not the per-print figure.
    assert classify("01JENTRY_total_filament_used") is None
    assert classify("OTHER_total_filament_used") is None
    assert classify("01JENTRY_progress") is None
    assert classify("01JENTRY_filament_used", domain="binary_sensor") is None
    assert classify("01JENTRY_filament_used", device_id=None) is None


async def test_one_active_slot_per_printer(hass: HomeAssistant) -> None:
    printer = add_from_fixture(hass, "moonraker_voron.json")
    await setup_respool(hass)
    slots = manager(hass).public_slots()
    assert len(slots) == 1
    slot = slots[0]
    assert slot["slot_id"] == active(printer)
    assert slot["adapter"] == "moonraker"
    assert slot["kind"] == "active"
    assert slot["label"] == "Voron 2.4 · Active spool"
    assert slot["printer"] == "Voron 2.4"
    assert slot["loaded"] is False
    assert slot["printer_key"] == {}
    assert slot["can_write"] is False
    assert slot["write_note"] == NOTE
    adapter = manager(hass).adapters["moonraker"]
    assert sorted(t.role for t in adapter.tracked.values()) == ["spoolman", "state", "used"]
    info = manager(hass).info()
    entry = next(a for a in info["adapters"] if a["key"] == "moonraker")
    assert entry == {
        "key": "moonraker",
        "name": "Moonraker (Klipper)",
        "ready": True,
        "support": "source",
    }


async def test_print_is_charged_when_it_ends(hass: HomeAssistant) -> None:
    printer = await bound_voron(hass)
    events = async_capture_events(hass, EVENT_CONSUMED)
    await run(
        hass,
        printer,
        ("print_state", "printing"),
        ("filament_used", "1.5"),
        ("print_state", "paused"),
        ("print_state", "printing"),
        ("filament_used", "3.0"),
    )
    assert consumed(hass) == 0
    # The final figure arrives just after the state.
    await run(hass, printer, ("print_state", "complete"), ("filament_used", "3.2"))
    assert consumed(hass) == 0
    await settle(hass)
    assert consumed(hass) == grams(hass, 3.2)
    assert len(events) == 1
    assert events[0].data["source"] == "print"
    assert events[0].data["slot_id"] == active(printer)
    # Back to standby: the figure shows 0, nothing more is charged.
    await run(hass, printer, ("print_state", "standby"), ("filament_used", "0.0"))
    await settle(hass)
    assert len(events) == 1

    # A cancelled print is charged what it used until it stopped.
    await run(
        hass,
        printer,
        ("print_state", "printing"),
        ("filament_used", "0.8"),
        ("print_state", "cancelled"),
    )
    await settle(hass)
    assert consumed(hass) == pytest.approx(grams(hass, 4.0), abs=0.002)
    assert len(events) == 2


async def test_figure_restarts_with_a_new_print(hass: HomeAssistant) -> None:
    printer = await bound_voron(hass)
    await run(
        hass,
        printer,
        ("print_state", "printing"),
        ("filament_used", "2.0"),
        ("print_state", "complete"),
    )
    await settle(hass)
    first = consumed(hass)
    # The next print starts while the old figure still shows, then it resets.
    await run(
        hass,
        printer,
        ("print_state", "printing"),
        ("filament_used", "2.0"),
        ("filament_used", "0.1"),
        ("filament_used", "0.5"),
        ("print_state", "error"),
    )
    await settle(hass)
    assert consumed(hass) == pytest.approx(first + grams(hass, 0.5), abs=0.002)


async def test_unavailable_figure_mid_print(hass: HomeAssistant) -> None:
    printer = await bound_voron(hass)
    await run(
        hass,
        printer,
        ("print_state", "printing"),
        ("filament_used", "1.0"),
        ("filament_used", "unavailable"),
        ("print_state", "unavailable"),
        ("print_state", "printing"),
        ("filament_used", "2.0"),
        ("print_state", "complete"),
    )
    await settle(hass)
    assert consumed(hass) == grams(hass, 2.0)


async def test_restart_mid_print(hass: HomeAssistant) -> None:
    printer = await bound_voron(hass)
    await run(hass, printer, ("print_state", "printing"), ("filament_used", "1.0"))
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert consumed(hass) == 0
    await run(hass, printer, ("filament_used", "2.0"), ("print_state", "complete"))
    await settle(hass)
    assert consumed(hass) == grams(hass, 2.0)


async def test_print_ended_while_home_assistant_was_down(hass: HomeAssistant) -> None:
    printer = await bound_voron(hass)
    await run(hass, printer, ("print_state", "printing"), ("filament_used", "1.0"))
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    assert await hass.config_entries.async_unload(entry.entry_id)
    await run(hass, printer, ("filament_used", "2.5"), ("print_state", "complete"))
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert consumed(hass) == grams(hass, 2.5)


async def test_nothing_charged_without_a_bound_spool(hass: HomeAssistant) -> None:
    printer = add_from_fixture(hass, "moonraker_voron.json")
    await setup_respool(hass)
    events = async_capture_events(hass, EVENT_CONSUMED)
    await run(
        hass,
        printer,
        ("print_state", "printing"),
        ("filament_used", "1.0"),
        ("print_state", "complete"),
    )
    await settle(hass)
    assert events == []


async def test_respool_counts_even_when_moonraker_reports_to_spoolman(
    hass: HomeAssistant,
) -> None:
    """By default Spoolman is only a copy: ReSpool counts the print itself."""
    with patch("custom_components.respool.spoolman.SpoolmanMirror.async_start"):
        printer = await bound_voron(hass, spoolman_url="http://spoolman.local:7912")
    manager(hass).registry.set_alias(SPOOL_ID, "spoolman_id", "7")
    await run(hass, printer, ("spool_id", "7"))
    assert manager(hass).public_slots()[0]["write_note"] == NOTE
    await run(
        hass,
        printer,
        ("print_state", "printing"),
        ("filament_used", "1.0"),
        ("print_state", "complete"),
    )
    await settle(hass)
    assert consumed(hass) == grams(hass, 1.0)


async def test_spoolman_counts_the_active_spool_already(hass: HomeAssistant) -> None:
    with patch("custom_components.respool.spoolman.SpoolmanMirror.async_start"):
        printer = await bound_voron(
            hass, spoolman_url="http://spoolman.local:7912", spoolman_read_usage=True
        )
    registry = manager(hass).registry
    registry.set_alias(SPOOL_ID, "spoolman_id", "7")
    await run(hass, printer, ("spool_id", "7"))
    assert manager(hass).public_slots()[0]["write_note"] == NOTE_SPOOLMAN
    await run(
        hass,
        printer,
        ("print_state", "printing"),
        ("filament_used", "1.0"),
        ("print_state", "complete"),
    )
    await settle(hass)
    assert consumed(hass) == 0
    # Moonraker's active Spoolman spool is another reel: ReSpool charges this one.
    await run(
        hass,
        printer,
        ("spool_id", "8"),
        ("print_state", "printing"),
        ("filament_used", "0.0"),
        ("filament_used", "1.0"),
        ("print_state", "complete"),
    )
    await settle(hass)
    assert consumed(hass) == grams(hass, 1.0)
    assert manager(hass).public_slots()[0]["write_note"] == NOTE
    diagnostics = manager(hass).adapters["moonraker"].diagnostics()
    assert diagnostics["meters"][printer.printer_device.id]["last"] == 1000.0


async def test_no_slot_without_a_filament_figure(hass: HomeAssistant) -> None:
    printer = add_from_fixture(hass, "moonraker_voron.json")
    er.async_get(hass).async_remove(printer.entities["filament_used"])
    await setup_respool(hass)
    assert manager(hass).public_slots() == []
    await run(hass, printer, ("print_state", "printing"), ("print_state", "complete"))
    assert manager(hass).adapters["moonraker"].meters == {}
