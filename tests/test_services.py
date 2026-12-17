"""Actions mirror the ops."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util
import pytest

from custom_components.respool.const import DOMAIN

from .helpers import SPOOL_ID, setup_respool, spool_record


async def act(hass: HomeAssistant, service: str, data: dict, response: bool = True):
    return await hass.services.async_call(
        DOMAIN, service, data, blocking=True, return_response=response
    )


async def test_actions(hass: HomeAssistant) -> None:
    await setup_respool(hass)
    created = await act(hass, "upsert_spool", {"spool": spool_record(aliases={})})
    assert created["created"] is True
    assert created["spool"]["id"] == SPOOL_ID

    weighed = await act(
        hass,
        "record_weight",
        {"spool_id": SPOOL_ID, "measured_g": 600, "measured_at": dt_util.utcnow()},
    )
    assert weighed["spool"]["remaining_g"] == 600

    used = await act(hass, "consume", {"spool_id": SPOOL_ID, "grams": 25})
    assert used["spool"]["consumed_g"] == 25

    slot = (await act(hass, "add_manual_slot", {"name": "Ender holder", "printer": "Ender 3"}))[
        "slot"
    ]
    assert slot["label"] == "Ender holder"
    assert slot["printer"] == "Ender 3"
    assigned = await act(hass, "assign_to_slot", {"spool_id": SPOOL_ID, "slot_id": slot["slot_id"]})
    assert assigned["spool"]["slot"]["slot_id"] == slot["slot_id"]
    assert assigned["spool"]["slot"]["source"] == "app"
    assert assigned["write"]["skipped"] is True

    slots = (await act(hass, "get_slots", {}))["slots"]
    assert slots[0]["spool_id"] == SPOOL_ID
    assert slots[0]["loaded"] is True

    unassigned = await act(hass, "unassign", {"spool_id": SPOOL_ID})
    assert unassigned["spool"]["slot"] is None

    await act(hass, "remove_manual_slot", {"slot_id": slot["slot_id"]}, response=False)
    assert (await act(hass, "get_slots", {}))["slots"] == []

    archived = await act(hass, "archive_spool", {"spool_id": SPOOL_ID})
    assert archived["spool"]["archived_at"]
    assert (await act(hass, "get_spools", {}))["spools"] == []
    assert len((await act(hass, "get_spools", {"include_archived": True}))["spools"]) == 1
    restored = await act(hass, "archive_spool", {"spool_id": SPOOL_ID, "restore": True})
    assert restored["spool"]["archived_at"] is None
    when = dt_util.utcnow() - timedelta(days=1)
    archived = await act(hass, "archive_spool", {"spool_id": SPOOL_ID, "archived_at": when})
    assert archived["spool"]["archived_at"].startswith(when.date().isoformat())

    deleted = await act(hass, "delete_spool", {"spool_id": SPOOL_ID})
    assert deleted["id"] == SPOOL_ID


async def test_action_errors(hass: HomeAssistant) -> None:
    entry = await setup_respool(hass)
    with pytest.raises(ServiceValidationError) as err:
        await act(hass, "consume", {"spool_id": SPOOL_ID, "grams": 5})
    assert err.value.translation_key == "op_failed"
    with pytest.raises(ServiceValidationError):
        await act(hass, "remove_manual_slot", {"slot_id": "bambu:x:ams:0:0"}, response=False)
    with pytest.raises(ServiceValidationError):
        await act(hass, "remove_manual_slot", {"slot_id": "manual:gone:manual:0:0"}, response=False)
    with pytest.raises(ServiceValidationError):
        await act(hass, "add_manual_slot", {"name": ""})
    await hass.config_entries.async_unload(entry.entry_id)
    with pytest.raises(ServiceValidationError) as err:
        await act(hass, "get_spools", {})
    assert err.value.translation_key == "not_loaded"


async def test_manual_adapter_off(hass: HomeAssistant) -> None:
    await setup_respool(hass, {"adapter_manual": False})
    with pytest.raises(ServiceValidationError):
        await act(hass, "add_manual_slot", {"name": "Holder"})
