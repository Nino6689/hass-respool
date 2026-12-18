"""WebSocket commands (contract section 3)."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.typing import WebSocketGenerator

from custom_components.respool.const import CONTRACT_VERSION

from .helpers import SPOOL_ID, SPOOL_ID_2, add_anycubic, setup_respool, spool_record


async def call(client, payload: dict[str, Any]) -> dict[str, Any]:
    await client.send_json_auto_id(payload)
    msg = await client.receive_json()
    assert msg["success"], msg
    return msg["result"]


async def apply(client, *ops: dict[str, Any]) -> list[dict[str, Any]]:
    return (await call(client, {"type": "respool/apply", "ops": list(ops)}))["results"]


async def test_info(hass: HomeAssistant, hass_ws_client: WebSocketGenerator) -> None:
    add_anycubic(hass)
    await setup_respool(hass)
    client = await hass_ws_client(hass)
    info = await call(client, {"type": "respool/info"})
    assert info["contract"] == CONTRACT_VERSION
    assert info["version"] == "0.2.1"
    assert info["spoolman"] == {"enabled": False, "read_usage": False, "url": None}
    assert info["low_threshold_pct"] == 15
    adapters = {a["key"]: a for a in info["adapters"]}
    assert adapters["anycubic"] == {
        "key": "anycubic",
        "name": "Anycubic",
        "ready": True,
        "support": "verified",
    }
    assert adapters["bambu"]["ready"] is False
    assert adapters["manual"]["ready"] is True
    assert {key: a["support"] for key, a in adapters.items()} == {
        "anycubic": "verified",
        "bambu": "source",
        "creality": "source",
        "elegoo": "source",
        "prusalink": "source",
        "moonraker": "source",
        "octoprint": "source",
        "contract": "source",
        "custom": "manual",
        "manual": "manual",
    }


async def test_commands_need_no_admin(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator, hass_read_only_access_token: str
) -> None:
    await setup_respool(hass)
    client = await hass_ws_client(hass, hass_read_only_access_token)
    assert (await call(client, {"type": "respool/info"}))["contract"] == 1
    results = await apply(client, {"op_id": "o1", "type": "upsert", "spool": spool_record()})
    assert results[0]["ok"]


async def test_not_loaded(hass: HomeAssistant, hass_ws_client: WebSocketGenerator) -> None:
    entry = await setup_respool(hass)
    await hass.config_entries.async_unload(entry.entry_id)
    client = await hass_ws_client(hass)
    for command in ("respool/info", "respool/spools", "respool/slots", "respool/subscribe"):
        await client.send_json_auto_id({"type": command})
        msg = await client.receive_json()
        assert not msg["success"]
        assert msg["error"]["code"] == "not_loaded"
    await client.send_json_auto_id({"type": "respool/apply", "ops": []})
    assert (await client.receive_json())["error"]["code"] == "not_loaded"


async def test_apply_every_op(hass: HomeAssistant, hass_ws_client: WebSocketGenerator) -> None:
    add_anycubic(hass)
    await setup_respool(hass)
    client = await hass_ws_client(hass)
    now = dt_util.utcnow().isoformat()
    results = await apply(
        client,
        {"op_id": "1", "type": "upsert", "spool": spool_record(id=SPOOL_ID_2, aliases={})},
        {"op_id": "2", "type": "measure", "id": SPOOL_ID_2, "measured_g": 812, "measured_at": now},
        {"op_id": "3", "type": "consume", "id": SPOOL_ID_2, "grams": 41.2, "source": "app"},
        {"op_id": "4", "type": "assign", "id": SPOOL_ID_2, "slot_id": "nope"},
        {"op_id": "5", "type": "unassign", "id": SPOOL_ID_2},
        {"op_id": "6", "type": "archive", "id": SPOOL_ID_2, "archived_at": now},
        {"op_id": "7", "type": "archive", "id": SPOOL_ID_2, "archived_at": None},
        {"op_id": "8", "type": "archive", "id": SPOOL_ID_2},
        {"op_id": "9", "type": "delete", "id": SPOOL_ID_2},
        {"op_id": "10", "type": "explode"},
        {"op_id": "11", "type": "consume", "id": SPOOL_ID_2, "grams": 1},
        "not an op",
        {"type": "upsert", "spool": spool_record()},
        {"op_id": "12", "type": "consume", "id": SPOOL_ID, "grams": 1, "source": 5},
        {"op_id": "13", "type": "measure", "id": SPOOL_ID_2, "measured_g": 1, "measured_at": "x"},
    )
    assert results[0]["ok"]
    assert results[0]["created"]
    assert results[1]["spool"]["remaining_g"] == 812
    assert results[2]["spool"]["remaining_g"] == 770.8
    assert results[2]["spool"]["consumed_g"] == 41.2
    assert not results[3]["ok"]
    assert "unknown slot" in results[3]["error"]
    assert results[4]["ok"]
    assert results[5]["spool"]["archived_at"]
    assert results[6]["spool"]["archived_at"] is None
    assert results[7]["spool"]["archived_at"]
    assert results[8] == {"op_id": "9", "ok": True, "error": None, "id": SPOOL_ID_2}
    assert "unknown op type" in results[9]["error"]
    assert "no spool" in results[10]["error"]
    assert results[11]["error"] == "each op must be an object"
    assert results[12]["error"] == "op_id is required"
    assert not results[13]["ok"]
    assert not results[14]["ok"]


async def test_apply_is_idempotent(hass: HomeAssistant, hass_ws_client: WebSocketGenerator) -> None:
    await setup_respool(hass)
    client = await hass_ws_client(hass)
    op_create = {"op_id": "c", "type": "upsert", "spool": spool_record()}
    op_use = {"op_id": "u", "type": "consume", "id": SPOOL_ID, "grams": 100}
    first = await apply(client, op_create, op_use)
    # The offline queue replays both: usage is charged once.
    second = await apply(client, op_create, op_use)
    assert first[1]["spool"]["consumed_g"] == 100
    assert second[1]["replayed"] is True
    assert second[1]["ok"] is True
    assert second[1]["spool"]["consumed_g"] == 100
    failed = await apply(client, {"op_id": "f", "type": "consume", "id": SPOOL_ID, "grams": -1})
    again = await apply(client, {"op_id": "f", "type": "consume", "id": SPOOL_ID, "grams": 5})
    assert not failed[0]["ok"]
    assert again[0]["replayed"]
    assert not again[0]["ok"]
    deleted = await apply(client, {"op_id": "d", "type": "delete", "id": SPOOL_ID})
    replay = await apply(client, {"op_id": "d", "type": "delete", "id": SPOOL_ID})
    assert deleted[0]["ok"]
    assert replay[0]["ok"]
    assert "spool" not in replay[0]


async def test_spools_and_slots(hass: HomeAssistant, hass_ws_client: WebSocketGenerator) -> None:
    add_anycubic(hass)
    await setup_respool(hass)
    client = await hass_ws_client(hass)
    await apply(
        client,
        {"op_id": "1", "type": "upsert", "spool": spool_record()},
        {"op_id": "2", "type": "upsert", "spool": spool_record(id=SPOOL_ID_2, aliases={})},
        {
            "op_id": "3",
            "type": "archive",
            "id": SPOOL_ID_2,
            "archived_at": dt_util.utcnow().isoformat(),
        },
    )
    active = await call(client, {"type": "respool/spools"})
    every = await call(client, {"type": "respool/spools", "include_archived": True})
    assert [s["id"] for s in active["spools"]] == [SPOOL_ID]
    assert len(every["spools"]) == 2
    slots = (await call(client, {"type": "respool/slots"}))["slots"]
    assert len(slots) == 4
    assert slots[0]["spool_id"] == SPOOL_ID


async def test_subscribe(hass: HomeAssistant, hass_ws_client: WebSocketGenerator) -> None:
    add_anycubic(hass)
    entry = await setup_respool(hass)
    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": "respool/subscribe"})
    msg = await client.receive_json()
    assert msg["success"]
    sub_id = msg["id"]
    snapshot = (await client.receive_json())["event"]
    assert snapshot["kind"] == "snapshot"
    assert snapshot["spools"] == []
    assert len(snapshot["slots"]) == 4

    other = await hass_ws_client(hass)
    await apply(other, {"op_id": "1", "type": "upsert", "spool": spool_record()})
    kinds = []
    for _ in range(3):
        event = (await client.receive_json())["event"]
        kinds.append(event["kind"])
        if event["kind"] == "slots":
            assert event["slots"][0]["spool_id"] == SPOOL_ID
    assert "spool" in kinds
    assert "slots" in kinds

    await apply(other, {"op_id": "2", "type": "delete", "id": SPOOL_ID})
    removed = None
    for _ in range(3):
        event = (await client.receive_json())["event"]
        if event["kind"] == "removed":
            removed = event
            break
    assert removed == {"kind": "removed", "id": SPOOL_ID}

    # A reload greets live subscribers with a fresh snapshot.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    event = (await client.receive_json())["event"]
    while event["kind"] != "snapshot":
        event = (await client.receive_json())["event"]
    assert event["kind"] == "snapshot"

    await client.send_json_auto_id({"type": "unsubscribe_events", "subscription": sub_id})
    msg = await client.receive_json()
    while msg.get("type") == "event":
        msg = await client.receive_json()
    assert msg["success"]
