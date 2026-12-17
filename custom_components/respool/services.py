"""Actions: the same operations as respool/apply, for automations and scripts."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.core import (
    HomeAssistant,
    ServiceCall,
    ServiceResponse,
    SupportsResponse,
    callback,
)
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv
import voluptuous as vol

from .const import DOMAIN
from .models import RecordError
from .websocket import loaded_manager

if TYPE_CHECKING:
    from .manager import RespoolManager

ATTR_SPOOL = "spool"
ATTR_SPOOL_ID = "spool_id"
ATTR_SLOT_ID = "slot_id"

SPOOL_ID = vol.Required(ATTR_SPOOL_ID)


def _manager(hass: HomeAssistant) -> RespoolManager:
    manager = loaded_manager(hass)
    if manager is None:
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key="not_loaded")
    return manager


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


async def _run(hass: HomeAssistant, op: dict[str, Any]) -> dict[str, Any]:
    manager = _manager(hass)
    result = (await manager.async_apply([op], remember=False))[0]
    if not result["ok"]:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="op_failed",
            translation_placeholders={"error": result["error"]},
        )
    result.pop("op_id", None)
    result.pop("error", None)
    result.pop("ok", None)
    return result


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the actions."""

    async def upsert_spool(call: ServiceCall) -> ServiceResponse:
        return await _run(hass, {"type": "upsert", "spool": dict(call.data[ATTR_SPOOL])})

    async def record_weight(call: ServiceCall) -> ServiceResponse:
        return await _run(
            hass,
            {
                "type": "measure",
                "id": call.data[ATTR_SPOOL_ID],
                "measured_g": call.data["measured_g"],
                "measured_at": _iso(call.data.get("measured_at")),
            },
        )

    async def assign_to_slot(call: ServiceCall) -> ServiceResponse:
        return await _run(
            hass,
            {"type": "assign", "id": call.data[ATTR_SPOOL_ID], "slot_id": call.data[ATTR_SLOT_ID]},
        )

    async def unassign(call: ServiceCall) -> ServiceResponse:
        return await _run(hass, {"type": "unassign", "id": call.data[ATTR_SPOOL_ID]})

    async def consume(call: ServiceCall) -> ServiceResponse:
        return await _run(
            hass,
            {
                "type": "consume",
                "id": call.data[ATTR_SPOOL_ID],
                "grams": call.data["grams"],
                "source": call.data.get("source") or "action",
            },
        )

    async def archive_spool(call: ServiceCall) -> ServiceResponse:
        if call.data.get("restore"):
            archived_at = None
        else:
            archived_at = _iso(call.data.get("archived_at")) or manager_now(hass)
        return await _run(
            hass, {"type": "archive", "id": call.data[ATTR_SPOOL_ID], "archived_at": archived_at}
        )

    async def delete_spool(call: ServiceCall) -> ServiceResponse:
        return await _run(hass, {"type": "delete", "id": call.data[ATTR_SPOOL_ID]})

    async def get_spools(call: ServiceCall) -> ServiceResponse:
        manager = _manager(hass)
        return {"spools": manager.registry.records(call.data["include_archived"])}

    async def get_slots(call: ServiceCall) -> ServiceResponse:
        return {"slots": _manager(hass).public_slots()}

    async def add_manual_slot(call: ServiceCall) -> ServiceResponse:
        try:
            slot = _manager(hass).add_manual_slot(call.data["name"], call.data.get("printer"))
        except RecordError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="op_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        return {"slot": slot}

    async def remove_manual_slot(call: ServiceCall) -> None:
        try:
            _manager(hass).remove_manual_slot(call.data[ATTR_SLOT_ID])
        except RecordError as err:
            raise ServiceValidationError(
                translation_domain=DOMAIN,
                translation_key="op_failed",
                translation_placeholders={"error": str(err)},
            ) from err

    registrations = {
        "upsert_spool": (
            upsert_spool,
            vol.Schema({vol.Required(ATTR_SPOOL): dict}),
            SupportsResponse.OPTIONAL,
        ),
        "record_weight": (
            record_weight,
            vol.Schema(
                {
                    SPOOL_ID: cv.string,
                    vol.Required("measured_g"): vol.All(vol.Coerce(float), vol.Range(min=0)),
                    vol.Optional("measured_at"): cv.datetime,
                }
            ),
            SupportsResponse.OPTIONAL,
        ),
        "assign_to_slot": (
            assign_to_slot,
            vol.Schema({SPOOL_ID: cv.string, vol.Required(ATTR_SLOT_ID): cv.string}),
            SupportsResponse.OPTIONAL,
        ),
        "unassign": (unassign, vol.Schema({SPOOL_ID: cv.string}), SupportsResponse.OPTIONAL),
        "consume": (
            consume,
            vol.Schema(
                {
                    SPOOL_ID: cv.string,
                    vol.Required("grams"): vol.All(
                        vol.Coerce(float), vol.Range(min=0, min_included=False)
                    ),
                    vol.Optional("source"): cv.string,
                }
            ),
            SupportsResponse.OPTIONAL,
        ),
        "archive_spool": (
            archive_spool,
            vol.Schema(
                {
                    SPOOL_ID: cv.string,
                    vol.Optional("archived_at"): cv.datetime,
                    vol.Optional("restore", default=False): cv.boolean,
                }
            ),
            SupportsResponse.OPTIONAL,
        ),
        "delete_spool": (
            delete_spool,
            vol.Schema({SPOOL_ID: cv.string}),
            SupportsResponse.OPTIONAL,
        ),
        "get_spools": (
            get_spools,
            vol.Schema({vol.Optional("include_archived", default=False): cv.boolean}),
            SupportsResponse.ONLY,
        ),
        "get_slots": (get_slots, vol.Schema({}), SupportsResponse.ONLY),
        "add_manual_slot": (
            add_manual_slot,
            vol.Schema({vol.Required("name"): cv.string, vol.Optional("printer"): cv.string}),
            SupportsResponse.OPTIONAL,
        ),
        "remove_manual_slot": (
            remove_manual_slot,
            vol.Schema({vol.Required(ATTR_SLOT_ID): cv.string}),
            SupportsResponse.NONE,
        ),
    }
    for name, (handler, schema, supports) in registrations.items():
        hass.services.async_register(DOMAIN, name, handler, schema, supports_response=supports)


def manager_now(hass: HomeAssistant) -> str:
    """Return now as ISO (for archive without a time)."""
    return _manager(hass).now_iso()
