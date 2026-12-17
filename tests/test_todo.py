"""The Filament to buy list."""

from __future__ import annotations

from datetime import date

from homeassistant.components.todo import DOMAIN as TODO_DOMAIN
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
import pytest
from pytest_homeassistant_custom_component.typing import WebSocketGenerator

from custom_components.respool.const import DOMAIN

from .helpers import SPOOL_ID, setup_respool, spool_record

ENTITY = "todo.respool_filament_to_buy"


async def items(hass: HomeAssistant) -> list[dict]:
    result = await hass.services.async_call(
        TODO_DOMAIN,
        "get_items",
        {},
        target={"entity_id": ENTITY},
        blocking=True,
        return_response=True,
    )
    return result[ENTITY]["items"]


async def test_low_spool_lands_on_the_list(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> None:
    entry = await setup_respool(hass)
    manager = entry.runtime_data
    await manager.async_apply(
        [
            {"type": "upsert", "spool": spool_record()},
            {"type": "consume", "id": SPOOL_ID, "grams": 900},
        ],
        remember=False,
    )
    await hass.async_block_till_done()
    listed = await items(hass)
    assert listed[0]["summary"] == "Blue PLA"
    assert "100 g left" in listed[0]["description"]

    await hass.services.async_call(
        TODO_DOMAIN,
        "add_item",
        {"item": "Glue stick", "due_date": "2026-12-24", "description": "for PETG"},
        target={"entity_id": ENTITY},
        blocking=True,
    )
    await hass.services.async_call(
        TODO_DOMAIN,
        "update_item",
        {"item": "Blue PLA", "status": "completed"},
        target={"entity_id": ENTITY},
        blocking=True,
    )
    listed = await items(hass)
    assert listed[0]["status"] == "completed"
    assert listed[1]["due"] == date(2026, 12, 24).isoformat()

    client = await hass_ws_client(hass)
    await client.send_json_auto_id(
        {"type": "todo/item/move", "entity_id": ENTITY, "uid": listed[1]["uid"]}
    )
    assert (await client.receive_json())["success"]
    await client.send_json_auto_id(
        {"type": "todo/item/move", "entity_id": ENTITY, "uid": "missing"}
    )
    assert not (await client.receive_json())["success"]
    assert (await items(hass))[0]["summary"] == "Glue stick"

    # Archiving removes ReSpool's item and keeps the user's.
    await manager.async_apply([{"type": "archive", "id": SPOOL_ID}], remember=False)
    await hass.async_block_till_done()
    assert [i["summary"] for i in await items(hass)] == ["Glue stick"]
    await hass.services.async_call(
        TODO_DOMAIN,
        "remove_item",
        {"item": "Glue stick"},
        target={"entity_id": ENTITY},
        blocking=True,
    )
    assert await items(hass) == []


async def test_update_missing_item(hass: HomeAssistant) -> None:
    entry = await setup_respool(hass)
    entity = next(
        e for e in hass.data["entity_components"][TODO_DOMAIN].entities if e.entity_id == ENTITY
    )
    from homeassistant.components.todo import TodoItem

    with pytest.raises(ServiceValidationError):
        await entity.async_update_todo_item(TodoItem(uid="nope", summary="x"))
    with pytest.raises(ServiceValidationError):
        await entity.async_update_todo_item(TodoItem(summary="x"))
    assert entry.domain == DOMAIN
