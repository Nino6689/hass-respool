"""Constants for the ReSpool integration."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any, Final
import uuid

DOMAIN: Final = "respool"
LOGGER = logging.getLogger(__package__)

# The app <-> integration contract version (docs/CONTRACT.md).
CONTRACT_VERSION: Final = 1

# Namespace for ReSpool IDs derived from a tag's factory UID (contract section 1).
RESPOOL_NAMESPACE: Final = uuid.UUID("31062f81-b5bd-4f86-a5f8-46367e841508")

STORAGE_KEY: Final = DOMAIN
STORAGE_VERSION: Final = 1
STORAGE_MINOR_VERSION: Final = 1
SAVE_DELAY: Final = 2.0

# How many op ids `respool/apply` remembers for idempotent replays.
OP_LOG_SIZE: Final = 2000

DEFAULT_FULL_G: Final = 1000.0

# Options
CONF_LOW_THRESHOLD: Final = "low_threshold_pct"
CONF_SPOOLMAN_URL: Final = "spoolman_url"
# Read usage that printers report to Spoolman. Off for new entries: ReSpool
# counts usage itself and Spoolman gets a copy. Entries made before the option
# existed keep reading (see spoolman_reads_usage).
CONF_SPOOLMAN_USAGE: Final = "spoolman_read_usage"
CONF_ALLOW_WRITES: Final = "allow_printer_writes"
CONF_ADAPTER_PREFIX: Final = "adapter_"

DEFAULT_LOW_THRESHOLD: Final = 15


def spoolman_reads_usage(options: Mapping[str, Any]) -> bool:
    """Return True when ReSpool reads usage back from Spoolman.

    Only with a Spoolman URL. An entry without the option predates it and read
    usage from Spoolman, so it keeps doing so until the user turns it off.
    """
    if not options.get(CONF_SPOOLMAN_URL):
        return False
    return bool(options.get(CONF_SPOOLMAN_USAGE, True))


# Custom slots: config subentries describing a slot of any printer.
SUBENTRY_CUSTOM_SLOT: Final = "custom_slot"
CONF_NAME: Final = "name"
CONF_MATERIAL_ENTITY: Final = "material_entity"
CONF_LOADED_ENTITY: Final = "loaded_entity"
CONF_COLOR_ENTITY: Final = "color_entity"
CONF_REMAINING_ENTITY: Final = "remaining_entity"
CONF_REMAINING_UNIT: Final = "remaining_unit"
CONF_USED_ENTITY: Final = "used_entity"
CONF_USED_MEASURE: Final = "used_measure"
CONF_USED_MODE: Final = "used_mode"
CONF_PRINTING_ENTITY: Final = "printing_entity"
REMAINING_PERCENT: Final = "percent"
REMAINING_GRAMS: Final = "grams"
MEASURE_MASS: Final = "mass"
MEASURE_LENGTH: Final = "length"
MODE_CUMULATIVE: Final = "cumulative"
MODE_PER_PRINT: Final = "per_print"
CUSTOM_ENTITY_KEYS: Final = (
    CONF_MATERIAL_ENTITY,
    CONF_LOADED_ENTITY,
    CONF_COLOR_ENTITY,
    CONF_REMAINING_ENTITY,
    CONF_USED_ENTITY,
    CONF_PRINTING_ENTITY,
)

# OctoPrint connections: config subentries with the address and API key the
# user gives ReSpool for one OctoPrint printer.
SUBENTRY_OCTOPRINT: Final = "octoprint"

# Adapter keys (also used in slot ids).
ADAPTER_ANYCUBIC: Final = "anycubic"
ADAPTER_BAMBU: Final = "bambu"
ADAPTER_CREALITY: Final = "creality"
ADAPTER_ELEGOO: Final = "elegoo"
ADAPTER_PRUSALINK: Final = "prusalink"
ADAPTER_MOONRAKER: Final = "moonraker"
ADAPTER_OCTOPRINT: Final = "octoprint"
ADAPTER_CONTRACT: Final = "contract"
ADAPTER_CUSTOM: Final = "custom"
ADAPTER_MANUAL: Final = "manual"

ADAPTER_KEYS: Final = (
    ADAPTER_ANYCUBIC,
    ADAPTER_BAMBU,
    ADAPTER_CREALITY,
    ADAPTER_ELEGOO,
    ADAPTER_PRUSALINK,
    ADAPTER_MOONRAKER,
    ADAPTER_OCTOPRINT,
    ADAPTER_CONTRACT,
    ADAPTER_CUSTOM,
    ADAPTER_MANUAL,
)

# `respool_consumed` source for a print charged to an active spool (contract 4.1).
SOURCE_PRINT: Final = "print"

# Adapter support levels (contract section 3).
SUPPORT_VERIFIED: Final = "verified"
SUPPORT_SOURCE: Final = "source"
SUPPORT_MANUAL: Final = "manual"

# Events (contract section 5).
EVENT_RUNNING_LOW: Final = "respool_running_low"
EVENT_EMPTY: Final = "respool_empty"
EVENT_CONSUMED: Final = "respool_consumed"
EVENT_UNASSIGNED: Final = "respool_unassigned"

# Internal dispatcher signals, suffixed with the config entry id.
SIGNAL_SPOOL_ADDED: Final = f"{DOMAIN}_spool_added_{{}}"
SIGNAL_SPOOL_UPDATED: Final = f"{DOMAIN}_spool_updated_{{}}"
SIGNAL_TOTALS_UPDATED: Final = f"{DOMAIN}_totals_updated_{{}}"
SIGNAL_TODO_UPDATED: Final = f"{DOMAIN}_todo_updated_{{}}"

# Repair issue ids.
ISSUE_SPOOLMAN_UNREACHABLE: Final = "spoolman_unreachable"
ISSUE_WRITE_REFUSED: Final = "write_refused_{}"
ISSUE_USAGE_UNASSIGNED: Final = "usage_unassigned_{}"
ISSUE_OCTOPRINT: Final = "octoprint_{}"

TAG_FORMATS: Final = frozenset(
    {
        "anycubic_ace",
        "elegoo",
        "tigertag",
        "openprinttag",
        "opentag3d",
        "openspool",
        "qidi",
        "creality_cfs",
        "bambu",
        "snapmaker",
        "none",
    }
)

ALIAS_KEYS: Final = (
    "anycubic_sku",
    "bambu_tray_uuid",
    "bambu_tag_uid",
    "spoolman_id",
    "tigertag_uid",
    "creality_serial",
)

# Typical densities (g/cm3), used only where a spool has none and a
# conversion from length is unavoidable.
DEFAULT_DENSITY: Final = {
    "PLA": 1.24,
    "PETG": 1.27,
    "PET": 1.27,
    "ABS": 1.04,
    "ASA": 1.07,
    "TPU": 1.21,
    "PC": 1.20,
    "PA": 1.14,
    "NYLON": 1.14,
    "HIPS": 1.04,
    "PVA": 1.23,
    "PP": 0.90,
}
FALLBACK_DENSITY: Final = 1.24
