"""WebSocket commands for the ReSpool app (contract section 3). None needs admin."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.util.hass_dict import HassKey
import voluptuous as vol

from .const import DOMAIN

if TYPE_CHECKING:
    from .manager import RespoolManager

# Live subscribers outlive a config entry reload; a new manager greets them
# with a fresh snapshot.
SUBSCRIBERS: HassKey[set[Callable[[dict[str, Any]], None]]] = HassKey(f"{DOMAIN}_subscribers")
MAX_OPS = 500


def subscribers(hass: HomeAssistant) -> set[Callable[[dict[str, Any]], None]]:
    """Return the live subscriber set."""
    return hass.data.setdefault(SUBSCRIBERS, set())


def loaded_manager(hass: HomeAssistant) -> RespoolManager | None:
    """Return the running manager, if ReSpool is loaded."""
    entries = hass.config_entries.async_loaded_entries(DOMAIN)
    return entries[0].runtime_data if entries else None


def _manager_or_error(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> RespoolManager | None:
    manager = loaded_manager(hass)
    if manager is None:
        connection.send_error(msg["id"], "not_loaded", "ReSpool is not set up or not loaded")
    return manager


@callback
def async_setup_websocket(hass: HomeAssistant) -> None:
    """Register the commands."""
    for command in (ws_info, ws_spools, ws_slots, ws_apply, ws_subscribe):
        websocket_api.async_register_command(hass, command)


@websocket_api.websocket_command({vol.Required("type"): "respool/info"})
@callback
def ws_info(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Return the contract version, adapters and settings."""
    if manager := _manager_or_error(hass, connection, msg):
        connection.send_result(msg["id"], manager.info())


@websocket_api.websocket_command(
    {
        vol.Required("type"): "respool/spools",
        vol.Optional("include_archived", default=False): bool,
    }
)
@callback
def ws_spools(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Return spool records."""
    if manager := _manager_or_error(hass, connection, msg):
        connection.send_result(
            msg["id"], {"spools": manager.registry.records(msg["include_archived"])}
        )


@websocket_api.websocket_command({vol.Required("type"): "respool/slots"})
@callback
def ws_slots(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Return every slot the adapters can see."""
    if manager := _manager_or_error(hass, connection, msg):
        connection.send_result(msg["id"], {"slots": manager.public_slots()})


@websocket_api.websocket_command(
    {
        vol.Required("type"): "respool/apply",
        vol.Required("ops"): vol.All(list, vol.Length(max=MAX_OPS)),
    }
)
@websocket_api.async_response
async def ws_apply(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Apply ops in order, idempotently by op_id."""
    if manager := _manager_or_error(hass, connection, msg):
        results = await manager.async_apply(msg["ops"])
        connection.send_result(msg["id"], {"results": results})


@websocket_api.websocket_command({vol.Required("type"): "respool/subscribe"})
@callback
def ws_subscribe(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Send a snapshot, then every change."""
    manager = _manager_or_error(hass, connection, msg)
    if manager is None:
        return
    msg_id = msg["id"]

    @callback
    def forward(message: dict[str, Any]) -> None:
        connection.send_message(websocket_api.event_message(msg_id, message))

    live = subscribers(hass)

    @callback
    def unsubscribe() -> None:
        live.discard(forward)

    connection.subscriptions[msg_id] = unsubscribe
    connection.send_result(msg_id)
    forward(manager.snapshot())
    live.add(forward)
