"""OctoPrint adapter: one active spool per printer, charged from the job's estimate."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    async_capture_events,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.respool.adapters.common import mm_to_grams
from custom_components.respool.adapters.meter import SETTLE_SECONDS
from custom_components.respool.adapters.octoprint import (
    MIN_FETCH_INTERVAL,
    NOTE,
    NOTE_SPOOLMAN,
    OctoPrintAdapter,
    job_summary,
    job_url,
    printing_state,
    used_estimate_mm,
)
from custom_components.respool.const import DOMAIN, EVENT_CONSUMED

from .helpers import SPOOL_ID, FakePrinter, add_from_fixture, set_state, setup_respool, spool_record

ENTRY_DATA = {
    "host": "octopi.local",
    "port": 80,
    "path": "/",
    "ssl": False,
    "verify_ssl": True,
    "username": "pi",
    "api_key": "SECRETKEY0123",
}
JOB_URL = "http://octopi.local/api/job"


def manager(hass: HomeAssistant):
    return hass.config_entries.async_loaded_entries(DOMAIN)[0].runtime_data


def active(printer: FakePrinter) -> str:
    return f"octoprint:{printer.printer_device.id}:active:0:0"


def consumed(hass: HomeAssistant) -> float:
    return round(manager(hass).registry.spools[SPOOL_ID].consumed_g, 3)


def grams(hass: HomeAssistant, mm: float) -> float:
    return round(mm_to_grams(mm, manager(hass).registry.spools[SPOOL_ID]), 3)


def job(length: float | None, completion: float | None, state: str = "Printing") -> dict:
    return {
        "job": {
            "file": {"name": "benchy.gcode", "path": "folder/benchy.gcode"},
            "estimatedPrintTime": 3600,
            "filament": None if length is None else {"tool0": {"length": length, "volume": 1.2}},
        },
        "progress": {"completion": completion, "filepos": 1, "printTime": 10},
        "state": state,
    }


def answer(aioclient_mock: AiohttpClientMocker, body: Any = None, *, status: int = 200) -> None:
    aioclient_mock.clear_requests()
    aioclient_mock.get(JOB_URL, json=body, status=status)


async def settle(hass: HomeAssistant) -> None:
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=SETTLE_SECONDS + 1))
    await hass.async_block_till_done()


def add_octoprint(hass: HomeAssistant, data: dict | None = None) -> FakePrinter:
    printer = add_from_fixture(hass, "octoprint_mk3.json")
    hass.config_entries.async_update_entry(
        printer.config_entry, data=ENTRY_DATA if data is None else data
    )
    return printer


async def bound(hass: HomeAssistant, data: dict | None = None, **options) -> FakePrinter:
    printer = add_octoprint(hass, data)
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


async def step(hass: HomeAssistant, printer: FakePrinter, key: str, value: str) -> None:
    set_state(hass, printer.entities[key], value)
    await hass.async_block_till_done()


async def later(hass: HomeAssistant, printer: FakePrinter, percent: str) -> None:
    """A coordinator refresh later: the job percentage changes."""
    with patch(
        "custom_components.respool.adapters.octoprint.time.monotonic",
        return_value=1e9 + float(percent),
    ):
        await step(hass, printer, "progress", percent)


# ------------------------------------------------------------------ helpers


def test_printing_state() -> None:
    for value in ("printing", "paused", "pausing", "cancelling", "finishing", "printing_sd"):
        assert printing_state(value) is True
    for value in ("operational", "offline", "error", "printing_streaming"):
        assert printing_state(value) is False
    assert printing_state("connecting") is None
    assert printing_state(None) is None


def test_job_url() -> None:
    assert str(job_url(ENTRY_DATA)) == JOB_URL
    assert (
        str(job_url(ENTRY_DATA | {"ssl": True, "port": 5000, "path": "/octoprint/"}))
        == "https://octopi.local:5000/octoprint/api/job"
    )
    assert str(job_url(ENTRY_DATA | {"path": ""})) == JOB_URL
    with pytest.raises(KeyError):
        job_url({"port": 80})


def test_used_estimate() -> None:
    assert used_estimate_mm(job(4000, 50)) == 2000
    assert used_estimate_mm(job(4000, 100.0)) == 4000
    assert used_estimate_mm(job(4000, 120)) == 4000
    # Two tools on one active spool: summed.
    two = job(1000, 50)
    two["job"]["filament"]["tool1"] = {"length": 3000, "volume": None}
    assert used_estimate_mm(two) == 2000
    # No analysis (an SD card print), no completion, nonsense: unknown.
    assert used_estimate_mm(job(None, 50)) is None
    assert used_estimate_mm(job(4000, None)) is None
    assert used_estimate_mm(job(0, 50)) is None
    assert used_estimate_mm({"job": {"filament": {"tool0": None}}, "progress": {}}) is None
    assert used_estimate_mm("not json") is None


def test_job_summary_leaves_the_file_out() -> None:
    summary = job_summary(job(4000, 50))
    assert summary == {
        "job": {"filament": {"tool0": {"length": 4000}}},
        "progress": {"completion": 50},
        "state": "Printing",
    }
    assert "benchy" not in str(summary)
    assert used_estimate_mm(summary) == 2000
    assert job_summary(job(None, None)) == {
        "job": {"filament": None},
        "progress": {"completion": None},
        "state": "Printing",
    }
    assert job_summary([]) == {}


def test_classify() -> None:
    adapter = OctoPrintAdapter.__new__(OctoPrintAdapter)

    def classify(unique_id: str, domain: str = "sensor", device_id: str | None = "dev", tk=None):
        entry = SimpleNamespace(
            domain=domain, unique_id=unique_id, device_id=device_id, translation_key=tk
        )
        return adapter.classify(entry, None)

    assert classify("Current State-uuid") == (("printer", "dev"), "state")
    assert classify("Job Percentage-uuid") == (("printer", "dev"), "progress")
    assert classify("renamed-uuid", tk="status") == (("printer", "dev"), "state")
    assert classify("Printing-uuid", domain="binary_sensor") is None
    assert classify("Current File-uuid") is None
    assert classify("Current State-uuid", device_id=None) is None


# --------------------------------------------------------------------- slots


async def test_one_active_slot_per_printer(hass: HomeAssistant) -> None:
    printer = add_octoprint(hass)
    await setup_respool(hass)
    slots = manager(hass).public_slots()
    assert len(slots) == 1
    slot = slots[0]
    assert slot["slot_id"] == active(printer)
    assert slot["adapter"] == "octoprint"
    assert slot["kind"] == "active"
    assert slot["label"] == "OctoPrint · Active spool"
    assert slot["can_write"] is False
    assert slot["write_note"] == NOTE
    adapter = manager(hass).adapters["octoprint"]
    assert sorted(t.role for t in adapter.tracked.values()) == ["progress", "state"]
    info = next(a for a in manager(hass).info()["adapters"] if a["key"] == "octoprint")
    assert info == {"key": "octoprint", "name": "OctoPrint", "ready": True, "support": "source"}


# --------------------------------------------------------------- consumption


async def test_print_is_charged_from_the_estimate(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    printer = await bound(hass)
    events = async_capture_events(hass, EVENT_CONSUMED)
    answer(aioclient_mock, job(4000, 0))
    await step(hass, printer, "state", "printing")
    assert aioclient_mock.mock_calls[0][3]["X-Api-Key"] == "SECRETKEY0123"
    answer(aioclient_mock, job(4000, 25))
    await later(hass, printer, "25")
    # Paused still counts as the same print.
    await step(hass, printer, "state", "paused")
    await step(hass, printer, "state", "printing")
    answer(aioclient_mock, job(4000, 60))
    await later(hass, printer, "60")
    assert consumed(hass) == 0
    answer(aioclient_mock, job(4000, 100, "Operational"))
    await step(hass, printer, "state", "finishing")
    await step(hass, printer, "state", "operational")
    await settle(hass)
    assert consumed(hass) == grams(hass, 4000)
    assert len(events) == 1
    assert events[0].data["source"] == "print"
    assert events[0].data["slot_id"] == active(printer)
    diagnostics = manager(hass).adapters["octoprint"].diagnostics()
    assert diagnostics["jobs"][printer.printer_device.id]["progress"]["completion"] == 100
    assert "SECRETKEY" not in str(diagnostics)
    assert "benchy" not in str(diagnostics)

    # The next print starts again from zero.
    answer(aioclient_mock, job(1000, 10))
    await step(hass, printer, "state", "printing")
    answer(aioclient_mock, job(1000, 100, "Operational"))
    await step(hass, printer, "state", "operational")
    await settle(hass)
    assert consumed(hass) == round(grams(hass, 4000) + grams(hass, 1000), 3)


async def test_cancelled_print_is_charged_what_was_printed(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    printer = await bound(hass)
    answer(aioclient_mock, job(4000, 5))
    await step(hass, printer, "state", "printing")
    answer(aioclient_mock, job(4000, 30))
    await later(hass, printer, "30")
    await step(hass, printer, "state", "cancelling")
    # After a cancel OctoPrint may have no completion any more: the last figure stands.
    answer(aioclient_mock, job(4000, None, "Operational"))
    await step(hass, printer, "state", "operational")
    await settle(hass)
    assert consumed(hass) == grams(hass, 1200)


async def test_reads_are_spaced_out(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    printer = await bound(hass)
    answer(aioclient_mock, job(4000, 1))
    await step(hass, printer, "state", "printing")
    calls = aioclient_mock.call_count
    # A percentage change right after the last read does not read again.
    await step(hass, printer, "progress", "2")
    assert aioclient_mock.call_count == calls
    assert MIN_FETCH_INTERVAL >= 20
    await later(hass, printer, "3")
    assert aioclient_mock.call_count == calls + 1
    # Not printing: no reads.
    answer(aioclient_mock, job(4000, 100, "Operational"))
    await step(hass, printer, "state", "operational")
    await settle(hass)
    calls = aioclient_mock.call_count
    await later(hass, printer, "100")
    assert aioclient_mock.call_count == calls


async def test_sd_card_print_charges_nothing(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    printer = await bound(hass)
    events = async_capture_events(hass, EVENT_CONSUMED)
    answer(aioclient_mock, job(None, 40))
    await step(hass, printer, "state", "printing_sd")
    answer(aioclient_mock, job(None, 100, "Operational"))
    await step(hass, printer, "state", "operational")
    await settle(hass)
    assert events == []


@pytest.mark.parametrize(
    ("failure", "error"),
    [
        ({"exc": aiohttp.ClientError("http://octopi.local secret")}, "ClientError"),
        ({"exc": TimeoutError()}, "TimeoutError"),
        ({"status": 403}, "OctoPrint answered 403"),
    ],
)
async def test_read_failures_are_kept_short(
    hass: HomeAssistant,
    aioclient_mock: AiohttpClientMocker,
    failure: dict,
    error: str,
) -> None:
    printer = await bound(hass)
    aioclient_mock.clear_requests()
    aioclient_mock.get(JOB_URL, **failure)
    await step(hass, printer, "state", "printing")
    adapter = manager(hass).adapters["octoprint"]
    assert adapter.errors == {printer.printer_device.id: error}
    # A good read clears it.
    answer(aioclient_mock, job(4000, 50))
    await later(hass, printer, "50")
    assert adapter.errors == {}


async def test_entry_without_a_key(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    data = {k: v for k, v in ENTRY_DATA.items() if k != "api_key"}
    printer = await bound(hass, data)
    await step(hass, printer, "state", "printing")
    adapter = manager(hass).adapters["octoprint"]
    assert adapter.errors[printer.printer_device.id].startswith("The OctoPrint entry")
    assert aioclient_mock.call_count == 0


async def test_print_under_way_at_startup(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    printer = add_octoprint(hass)
    set_state(hass, printer.entities["state"], "printing")
    answer(aioclient_mock, job(2000, 50))
    await setup_respool(hass)
    await manager(hass).async_apply(
        [
            {"type": "upsert", "spool": spool_record(aliases={})},
            {"type": "assign", "id": SPOOL_ID, "slot_id": active(printer)},
        ],
        remember=False,
    )
    await hass.async_block_till_done()
    assert aioclient_mock.call_count == 1
    answer(aioclient_mock, job(2000, 100, "Operational"))
    await step(hass, printer, "state", "operational")
    await settle(hass)
    assert consumed(hass) == grams(hass, 2000)


async def test_no_spool_assigned_charges_nothing(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    printer = add_octoprint(hass)
    await setup_respool(hass)
    events = async_capture_events(hass, EVENT_CONSUMED)
    answer(aioclient_mock, job(4000, 10))
    await step(hass, printer, "state", "printing")
    answer(aioclient_mock, job(4000, 100, "Operational"))
    await step(hass, printer, "state", "operational")
    await settle(hass)
    assert events == []


async def test_read_usage_from_spoolman_leaves_prints_to_spoolman(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    with patch("custom_components.respool.spoolman.SpoolmanMirror.async_start"):
        printer = await bound(
            hass, spoolman_url="http://spoolman.local:7912", spoolman_read_usage=True
        )
    assert manager(hass).public_slots()[0]["write_note"] == NOTE
    manager(hass).registry.set_alias(SPOOL_ID, "spoolman_id", "7")
    manager(hass).async_slots_changed()
    await hass.async_block_till_done()
    assert manager(hass).public_slots()[0]["write_note"] == NOTE_SPOOLMAN
    answer(aioclient_mock, job(4000, 10))
    await step(hass, printer, "state", "printing")
    answer(aioclient_mock, job(4000, 100, "Operational"))
    await step(hass, printer, "state", "operational")
    await settle(hass)
    assert consumed(hass) == 0


async def test_unload_cancels_reads(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    printer = await bound(hass)
    answer(aioclient_mock, job(4000, 10))
    await step(hass, printer, "state", "printing")
    entry = hass.config_entries.async_loaded_entries(DOMAIN)[0]
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
