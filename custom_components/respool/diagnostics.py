"""Diagnostics for ReSpool, which people attach to public issues.

Tag UIDs, keys and the names users give their devices are redacted; the
Spoolman URL keeps only its host.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.core import HomeAssistant

from .const import CONF_SPOOLMAN_URL
from .spoolman import url_host

if TYPE_CHECKING:
    from . import RespoolConfigEntry

TO_REDACT = {
    "tag_uids",
    "tag_uid",
    "bambu_tag_uid",
    "tigertag_uid",
    "creality_serial",
    "access_token",
    "token",
    "entity_picture",
    "password",
    "serial",
    "serial_number",
    "ip_address",
    "mac",
    "mac_address",
    "api_key",
    # The name a user gave a device, and the slot fields made from it. The
    # slot id says which printer, unit and slot it is.
    "name_by_user",
    "printer",
    "unit",
    "label",
}


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: RespoolConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for the config entry."""
    manager = entry.runtime_data
    options = dict(entry.options)
    options[CONF_SPOOLMAN_URL] = url_host(options.get(CONF_SPOOLMAN_URL))
    return async_redact_data(
        {
            "options": options,
            "manager": manager.diagnostics(),
            "spools": manager.registry.records(include_archived=True),
            "slots": manager.public_slots(),
            "manual_slots": len(manager.registry.manual_slots),
            # What a field report replays (docs/FIELD_REPORTS.md).
            "printer_integrations": manager.printer_snapshot(),
            "todo_items": len(manager.registry.todo),
        },
        TO_REDACT,
    )
