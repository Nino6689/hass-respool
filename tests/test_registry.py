"""Registry operations, crossings, the to-do list and storage."""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import patch

from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import async_capture_events

from custom_components.respool.const import (
    EVENT_CONSUMED,
    EVENT_EMPTY,
    EVENT_RUNNING_LOW,
    STORAGE_KEY,
)
from custom_components.respool.models import RecordError
from custom_components.respool.registry import RespoolStore, SpoolRegistry

from .helpers import SPOOL_ID, SPOOL_ID_2, spool_record


async def make(hass: HomeAssistant, threshold: float = 15) -> SpoolRegistry:
    registry = SpoolRegistry(hass, threshold)
    await registry.async_load()
    return registry


async def test_upsert_creates_and_updates(hass: HomeAssistant) -> None:
    registry = await make(hass)
    seen: list[tuple[str, str]] = []
    unsub = registry.async_add_listener(lambda kind, sid: seen.append((kind, sid)))
    entry, created = registry.upsert(spool_record())
    assert created
    assert entry.record["created_at"]
    entry, created = registry.upsert({"id": SPOOL_ID.upper(), "name": "Renamed"})
    assert not created
    assert entry.record["name"] == "Renamed"
    assert entry.record["brand"] == "Anycubic"
    assert seen == [("added", SPOOL_ID), ("updated", SPOOL_ID)]
    unsub()
    with pytest.raises(RecordError):
        registry.upsert({"id": SPOOL_ID, "full_g": "heavy"})
    # A failed upsert leaves the record untouched.
    assert registry.spools[SPOOL_ID].record["full_g"] == 1000
    with pytest.raises(RecordError):
        registry.upsert("nope")  # type: ignore[arg-type]
    with pytest.raises(RecordError):
        registry.upsert({"name": "no id"})


async def test_upsert_can_carry_measurement_and_archive(hass: HomeAssistant) -> None:
    registry = await make(hass)
    measured_at = (dt_util.utcnow() + timedelta(seconds=1)).isoformat()
    entry, _ = registry.upsert(
        spool_record(measured_g=500, measured_at=measured_at, archived_at=None, location="Shelf")
    )
    assert entry.remaining_g == 500
    assert entry.record["location"] == "Shelf"
    entry, _ = registry.upsert({"id": SPOOL_ID, "archived_at": dt_util.utcnow().isoformat()})
    assert entry.archived
    # An older updated_at does not overwrite last-writer-wins fields.
    old = (dt_util.utcnow() - timedelta(days=1)).isoformat()
    entry, _ = registry.upsert({"id": SPOOL_ID, "location": "Old", "updated_at": old})
    assert entry.record["location"] == "Shelf"


async def test_newest_measurement_wins(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    registry = await make(hass)
    registry.upsert(spool_record())
    now = dt_util.utcnow()
    registry.consume(SPOOL_ID, 100, "anycubic", "slot")
    freezer.tick(timedelta(minutes=10))
    entry, applied = registry.measure(SPOOL_ID, 812, (now + timedelta(minutes=5)).isoformat())
    assert applied
    assert entry.remaining_g == 812
    # An older reading (e.g. replayed from an offline queue) is ignored.
    entry, applied = registry.measure(SPOOL_ID, 900, now.isoformat())
    assert not applied
    assert entry.remaining_g == 812
    freezer.tick(timedelta(minutes=10))
    registry.consume(SPOOL_ID, 41.2, "anycubic", "slot")
    assert registry.public(SPOOL_ID)["remaining_g"] == 770.8
    # A reading taken before the latest usage still excludes it only if older.
    entry, applied = registry.measure(SPOOL_ID, 700, None)
    assert applied
    assert entry.remaining_g == 700
    with pytest.raises(RecordError):
        registry.measure(SPOOL_ID, None, None)
    with pytest.raises(RecordError):
        registry.measure(SPOOL_ID, -5, None)


async def test_consume_fires_event_and_validates(hass: HomeAssistant) -> None:
    registry = await make(hass)
    events = async_capture_events(hass, EVENT_CONSUMED)
    registry.upsert(spool_record())
    registry.consume(SPOOL_ID, 12.345, "anycubic", "anycubic:dev:ace:0:0")
    await hass.async_block_till_done()
    assert events[0].data == {
        "id": SPOOL_ID,
        "grams": 12.35,
        "source": "anycubic",
        "slot_id": "anycubic:dev:ace:0:0",
    }
    for bad in (0, -1, None, "5"):
        with pytest.raises(RecordError):
            registry.consume(SPOOL_ID, bad, "x")
    with pytest.raises(RecordError):
        registry.consume(SPOOL_ID_2, 5, "x")
    with pytest.raises(RecordError):
        registry.get("not-a-uuid")


async def test_running_low_and_empty_fire_once_per_crossing(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    registry = await make(hass)
    low = async_capture_events(hass, EVENT_RUNNING_LOW)
    empty = async_capture_events(hass, EVENT_EMPTY)
    registry.upsert(spool_record())
    registry.consume(SPOOL_ID, 800, "x")
    assert not low
    registry.consume(SPOOL_ID, 60, "x")  # 140 g = 14 %
    registry.consume(SPOOL_ID, 10, "x")
    await hass.async_block_till_done()
    assert len(low) == 1
    assert low[0].data == {
        "id": SPOOL_ID,
        "name": "Blue PLA",
        "remaining_g": 140.0,
        "remaining_pct": 14.0,
    }
    assert len(registry.todo) == 1
    assert registry.todo[0]["spool_id"] == SPOOL_ID
    assert "130 g left" in registry.todo[0]["description"]
    registry.consume(SPOOL_ID, 500, "x")
    registry.consume(SPOOL_ID, 5, "x")
    await hass.async_block_till_done()
    assert len(empty) == 1
    assert empty[0].data == {"id": SPOOL_ID, "name": "Blue PLA"}
    # Restocked: a new weighing above the threshold clears the item; the next
    # crossing fires again.
    freezer.tick(timedelta(seconds=1))
    # A reading stamped in the future (phone clock ahead) is clamped to now.
    registry.measure(SPOOL_ID, 1000, (dt_util.utcnow() + timedelta(hours=1)).isoformat())
    assert registry.spools[SPOOL_ID].measured_at == dt_util.utcnow()
    assert registry.todo == []
    freezer.tick(timedelta(seconds=1))
    registry.consume(SPOOL_ID, 900, "x")
    await hass.async_block_till_done()
    assert len(low) == 2


async def test_todo_item_removed_on_archive_and_delete(hass: HomeAssistant) -> None:
    registry = await make(hass)
    registry.upsert(spool_record())
    registry.upsert(spool_record(id=SPOOL_ID_2, name="Other"))
    registry.consume(SPOOL_ID, 900, "x")
    registry.consume(SPOOL_ID_2, 900, "x")
    registry.async_todo_create({"summary": "Nozzle 0.4", "status": "needs_action"})
    assert len(registry.todo) == 3
    registry.archive(SPOOL_ID, dt_util.utcnow().isoformat())
    assert [i["summary"] for i in registry.todo] == ["Other", "Nozzle 0.4"]
    registry.delete(SPOOL_ID_2)
    # The user's own item is kept.
    assert [i["summary"] for i in registry.todo] == ["Nozzle 0.4"]
    # Restoring an archived, still-low spool counts as a new crossing.
    registry.archive(SPOOL_ID, None)
    assert len(registry.todo) == 2


async def test_threshold_change_reevaluates(hass: HomeAssistant) -> None:
    registry = await make(hass)
    low = async_capture_events(hass, EVENT_RUNNING_LOW)
    registry.upsert(spool_record())
    registry.consume(SPOOL_ID, 750, "x")  # 25 %
    registry.async_set_threshold(30)
    await hass.async_block_till_done()
    assert len(low) == 1
    registry.async_set_threshold(10)
    assert registry.todo == []


async def test_todo_edits(hass: HomeAssistant) -> None:
    registry = await make(hass)
    changes: list[int] = []
    unsub = registry.async_add_todo_listener(lambda: changes.append(1))
    registry.upsert(spool_record())
    registry.consume(SPOOL_ID, 900, "x")
    auto = registry.todo[0]
    registry.async_todo_create({"summary": "Glue stick"})
    user = registry.todo[1]
    registry.async_todo_update(auto["uid"], {"status": "completed"})
    assert registry.todo[0]["status"] == "completed"
    # Editing the text of a ReSpool item stops automatic text updates.
    registry.async_todo_update(auto["uid"], {"summary": "Buy blue PLA"})
    registry.consume(SPOOL_ID, 10, "x")
    assert registry.todo[0]["summary"] == "Buy blue PLA"
    registry.async_todo_move(user["uid"], None)
    assert registry.todo[0]["uid"] == user["uid"]
    registry.async_todo_move(user["uid"], auto["uid"])
    assert registry.todo[1]["uid"] == user["uid"]
    with pytest.raises(RecordError):
        registry.async_todo_move("missing", None)
    with pytest.raises(RecordError):
        registry.async_todo_move(user["uid"], "missing")
    with pytest.raises(RecordError):
        registry.async_todo_update("missing", {})
    registry.async_todo_delete([user["uid"]])
    assert len(registry.todo) == 1
    unsub()
    assert changes


async def test_op_log_keeps_newest(hass: HomeAssistant) -> None:
    registry = await make(hass)
    with patch("custom_components.respool.registry.OP_LOG_SIZE", 3):
        for n in range(5):
            registry.remember_op(f"op{n}", {"ok": True})
    assert registry.op_count == 3
    assert registry.op_result("op0") is None
    assert registry.op_result("op4") == {"ok": True}


async def test_manual_slots(hass: HomeAssistant) -> None:
    registry = await make(hass)
    key = registry.add_manual_slot("Holder", None)
    assert registry.manual_slots[key] == {"name": "Holder", "printer": None}
    with pytest.raises(RecordError):
        registry.add_manual_slot("", None)
    registry.remove_manual_slot(key)
    with pytest.raises(RecordError):
        registry.remove_manual_slot(key)


async def test_storage_round_trip(hass: HomeAssistant, hass_storage: dict[str, Any]) -> None:
    registry = await make(hass)
    registry.upsert(spool_record())
    registry.consume(SPOOL_ID, 900, "x")
    registry.remember_op("op", {"ok": True})
    registry.adapter_state["anycubic"] = {"used": {"r1": 3.0}}
    await registry.async_save_now()
    assert hass_storage[STORAGE_KEY]["version"] == 1
    again = await make(hass)
    assert again.spools[SPOOL_ID].remaining_g == pytest.approx(100)
    # Crossing flags are restored silently, so no duplicate event on restart.
    assert again.spools[SPOOL_ID].low
    assert again.op_result("op") == {"ok": True}
    assert again.adapter_state["anycubic"]["used"]["r1"] == 3.0
    await again.async_remove_store()


async def test_store_migration_hook(hass: HomeAssistant) -> None:
    store = RespoolStore(hass, 1, STORAGE_KEY)
    migrated = await store._async_migrate_func(1, 0, {"spools": {}})
    assert migrated["todo"] == []
    with pytest.raises(NotImplementedError):
        await store._async_migrate_func(2, 0, {})
