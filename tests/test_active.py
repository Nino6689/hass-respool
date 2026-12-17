"""Active spools (contract 4.1) and the usage meter behind them."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import (
    async_capture_events,
    async_fire_time_changed,
)

from custom_components.respool.adapters.base import Adapter
from custom_components.respool.adapters.common import mm_to_grams
from custom_components.respool.adapters.meter import SETTLE_SECONDS, UsageMeter, to_canonical
from custom_components.respool.const import DOMAIN, EVENT_CONSUMED, SOURCE_PRINT

from .helpers import SPOOL_ID, setup_respool, spool_record

SLOT = "dummy:dev1:active:0:0"


class DummyAdapter(Adapter):
    """An adapter with one active slot whose printer reports odd things."""

    key = "dummy"
    name = "Dummy"

    loaded: bool | None = False
    printer_key: dict[str, str] = {}  # noqa: RUF012 - set per test

    def slots(self):
        slot = self.active_slot("dev1", "Voron", write_note="Bind the reel you load.")
        slot.loaded = self.loaded
        slot.printer_key = dict(self.printer_key)
        return [slot]


def manager(hass: HomeAssistant):
    return hass.config_entries.async_loaded_entries(DOMAIN)[0].runtime_data


async def setup_dummy(hass: HomeAssistant) -> DummyAdapter:
    await setup_respool(hass)
    mgr = manager(hass)
    adapter = DummyAdapter(hass, mgr)
    mgr.adapters[adapter.key] = adapter
    mgr.async_slots_changed()
    await hass.async_block_till_done()
    return adapter


def slot(hass: HomeAssistant) -> dict:
    return next(s for s in manager(hass).public_slots() if s["slot_id"] == SLOT)


def consumed(hass: HomeAssistant) -> float:
    return round(manager(hass).registry.spools[SPOOL_ID].consumed_g, 3)


async def apply(hass: HomeAssistant, *ops: dict) -> list[dict]:
    results = await manager(hass).async_apply(list(ops), remember=False)
    await hass.async_block_till_done()
    return results


async def test_active_slot_shape_and_binding(hass: HomeAssistant) -> None:
    adapter = await setup_dummy(hass)
    adapter.printer_key = {"anycubic_sku": "AHPLGY-106-A30001"}
    public = slot(hass)
    assert public["kind"] == "active"
    assert public["label"] == "Voron · Active spool"
    assert public["printer"] == "Voron"
    assert public["unit"] is None
    assert public["loaded"] is False
    assert public["printer_key"] == {}
    assert public["can_write"] is False
    assert public["write_note"] == "Bind the reel you load."

    # A spool whose alias the "printer" reports is still not bound by the printer.
    await apply(hass, {"type": "upsert", "spool": spool_record()})
    manager(hass).async_slots_changed()
    await hass.async_block_till_done()
    assert manager(hass).registry.spools[SPOOL_ID].slot_id is None

    result = await apply(hass, {"type": "assign", "id": SPOOL_ID, "slot_id": SLOT})
    assert result[0]["write"]["skipped"] is True
    assert slot(hass)["loaded"] is True
    assert slot(hass)["spool_id"] == SPOOL_ID

    # Reported loaded, then empty, then a different reel: the binding stays.
    for loaded, key in ((True, {}), (False, {}), (True, {"anycubic_sku": "OTHER-000001"})):
        adapter.loaded = loaded
        adapter.printer_key = key
        manager(hass).async_slots_changed()
        await hass.async_block_till_done()
        assert manager(hass).registry.spools[SPOOL_ID].slot_id == SLOT
    assert slot(hass)["loaded"] is True

    await apply(hass, {"type": "unassign", "id": SPOOL_ID})
    assert slot(hass)["loaded"] is False


async def test_length_uses_the_bound_spools_density_and_diameter(hass: HomeAssistant) -> None:
    await setup_dummy(hass)
    events = async_capture_events(hass, EVENT_CONSUMED)
    record = spool_record(aliases={}, material="PETG", density=1.27, diameter_mm=2.85)
    await apply(
        hass,
        {"type": "upsert", "spool": record},
        {"type": "assign", "id": SPOOL_ID, "slot_id": SLOT},
    )
    mgr = manager(hass)
    mgr.charge_slot_length(SLOT, 1000.0, SOURCE_PRINT)
    await hass.async_block_till_done()
    expected = mm_to_grams(1000.0, mgr.registry.spools[SPOOL_ID])
    assert expected == pytest.approx(8.10, abs=0.01)
    assert consumed(hass) == pytest.approx(expected, abs=0.001)
    assert events[-1].data["source"] == "print"
    assert events[-1].data["slot_id"] == SLOT
    # Nothing bound, or nothing used: nothing charged.
    await apply(hass, {"type": "unassign", "id": SPOOL_ID})
    mgr.charge_slot_length(SLOT, 500.0, SOURCE_PRINT)
    mgr.charge_slot_length("dummy:x:active:0:0", 0.0, SOURCE_PRINT)
    await hass.async_block_till_done()
    assert len(events) == 1


def test_to_canonical() -> None:
    assert to_canonical(1.5, "m", "length", "mm") == 1500.0
    assert to_canonical(12.0, None, "length", "mm") == 12.0
    assert to_canonical(2.0, "cm", "length", "mm") == 20.0
    assert to_canonical(0.25, "kg", "mass", "g") == 250.0
    assert to_canonical(7.0, " G ", "mass", "g") == 7.0
    assert to_canonical(1.0, "furlong", "length", "mm") is None


async def meter_for(hass: HomeAssistant, *, per_print: bool) -> tuple[UsageMeter, list[float]]:
    adapter = await setup_dummy(hass)
    charges: list[float] = []
    return UsageMeter(adapter, "m1", per_print=per_print, charge=charges.append), charges


async def test_meter_per_print_without_state(hass: HomeAssistant) -> None:
    meter, charges = await meter_for(hass, per_print=True)
    meter.reading(None)  # unavailable
    meter.reading(5.0)  # first reading only seeds
    meter.reading(7.5)
    meter.reading(7.5)
    meter.reading(-1.0)  # garbage
    meter.reading(1.0)  # a new print started from zero
    meter.reading(3.0)
    assert charges == [2.5, 1.0, 2.0]


async def test_meter_cumulative_never_charges_a_drop(hass: HomeAssistant) -> None:
    meter, charges = await meter_for(hass, per_print=False)
    meter.reading(100.0)
    meter.reading(140.0)
    meter.reading(0.0)  # counter or reel reset: re-base, charge nothing
    meter.reading(5.0)
    assert charges == [40.0, 5.0]


async def test_meter_collects_a_print_and_charges_after_it_settles(hass: HomeAssistant) -> None:
    meter, charges = await meter_for(hass, per_print=True)
    meter.reading(0.0)
    meter.printing(None)  # unknown state: ignored
    meter.printing(True)
    meter.printing(True)
    meter.reading(10.0)
    meter.reading(25.0)
    meter.printing(False)
    meter.printing(False)
    # The final figure arrives just after the state changed.
    meter.reading(26.0)
    assert charges == []
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=SETTLE_SECONDS + 1))
    await hass.async_block_till_done()
    assert charges == [26.0]
    assert meter.job is None
    # A stopped print with nothing used charges nothing.
    meter.printing(True)
    meter.finish()
    assert charges == [26.0]


async def test_meter_new_print_before_the_last_one_settled(hass: HomeAssistant) -> None:
    meter, charges = await meter_for(hass, per_print=True)
    meter.reading(0.0)
    meter.printing(True)
    meter.reading(4.0)
    meter.printing(False)
    meter.printing(True)
    assert charges == [4.0]
    meter.reading(0.5)  # the figure starts again
    meter.printing(False)
    meter.async_shutdown()  # no timer left behind; the ending print waits for resume
    assert charges == [4.0]
    meter.resume(0.5, False)
    assert charges == [4.0, 0.5]


async def test_meter_resume_after_restart(hass: HomeAssistant) -> None:
    meter, charges = await meter_for(hass, per_print=True)
    meter.reading(0.0)
    meter.printing(True)
    meter.reading(1.2)
    # Home Assistant restarts: a new meter object over the same persisted state.
    again = UsageMeter(meter.adapter, "m1", per_print=True, charge=charges.append)
    again.resume(3.4, True)  # still printing, more used meanwhile
    assert charges == []
    assert again.job == {"acc": pytest.approx(3.4), "ending": False}
    again.resume(None, None)  # the printer integration isn't up yet
    assert charges == []
    again.resume(5.0, False)  # finished while we were down
    assert charges == [pytest.approx(5.0)]
    # Back up mid-way through a print that started while we were down: what it
    # used so far is charged now, the rest when it ends.
    again.resume(0.2, True)
    assert charges == [pytest.approx(5.0), pytest.approx(0.2)]
    assert again.job == {"acc": 0.0, "ending": False}
