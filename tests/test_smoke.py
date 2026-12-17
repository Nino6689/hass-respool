"""Smoke test."""

from homeassistant.core import HomeAssistant

from .helpers import SPOOL_ID, add_anycubic, setup_respool, spool_record


async def test_smoke(hass: HomeAssistant, hass_ws_client) -> None:
    add_anycubic(hass)
    await setup_respool(hass)
    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": "respool/info"})
    msg = await client.receive_json()
    assert msg["success"], msg
    await client.send_json_auto_id(
        {
            "type": "respool/apply",
            "ops": [{"op_id": "a", "type": "upsert", "spool": spool_record()}],
        }
    )
    msg = await client.receive_json()
    assert msg["success"], msg
    await hass.async_block_till_done()
    await client.send_json_auto_id({"type": "respool/slots"})
    msg = await client.receive_json()
    print(msg)
    slot1 = next(s for s in msg["result"]["slots"] if s["slot_id"].endswith(":ace:0:0"))
    assert slot1["spool_id"] == SPOOL_ID
