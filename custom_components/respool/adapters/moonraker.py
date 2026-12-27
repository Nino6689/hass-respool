"""Moonraker / Klipper adapter (custom integration `moonraker`).

Shapes relied on, read from marcolivierarsenault/moonraker-home-assistant
main at e20ac3a108d80d614714de7c07021b83561ca3a1 (= release 1.15.1). Not
verified on a printer.

* Every sensor's unique_id is `{config entry id}_{key}` (sensor.py#L1220),
  with English names and no translation_key. All sit on one device per
  config entry, identifiers `(moonraker, entry_id)` (entity.py#L19-26).
* `print_state` (sensor.py#L84-93): Klipper's `print_stats.state`, one of
  standby, printing, paused, complete, cancelled, error (const.py#L124-133).
* `filament_used` (sensor.py#L215-225): `print_stats.filament_used / 1000`,
  in metres, for the current print only. Klipper starts it again from zero
  when a new file is loaded; it keeps the final figure while the state is
  complete, cancelled or error, and the sensor shows 0 in standby
  (empty_result_when_standby, sensor.py#L1259-1264). No state_class.
* `total_filament_used` (sensor.py#L809-820, metres, total increasing) is the
  job history total. ReSpool does not use it, so the key must not be mistaken
  for `filament_used`.
* `spool_id` (sensor.py#L889-911): Spoolman's active spool, only created when
  Moonraker has Spoolman set up. Moonraker then reports usage to Spoolman
  itself. ReSpool counts the print anyway, unless the user turned on "Read
  usage from Spoolman" and the bound spool is the one Moonraker reports.
* QIDI Box slots (`box_slot{n}_filament`) and Snapmaker U1 extruder sensors
  (`e{n}_filament_info`) exist for those printers only; this adapter does not
  read them yet.

Klipper has no reel reader, so each printer gets one active spool (contract
4.1) that the user binds. Each print's `filament_used` is charged to it when
the print completes, is cancelled or fails, converted to grams with the
bound spool's own diameter and density.
"""

from __future__ import annotations

from typing import Any

from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT
from homeassistant.core import State, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er

from ..const import ADAPTER_MOONRAKER, LOGGER, SOURCE_PRINT, SUPPORT_SOURCE
from ..models import Slot, to_float
from .base import EntityAdapter, Tracked, active_slot_id, device_label, state_value
from .meter import UsageMeter, to_canonical

DOMAIN = "moonraker"
ROLES = {"print_state": "state", "filament_used": "used", "spool_id": "spoolman"}
PRINTING = {"printing", "paused"}
NOT_PRINTING = {"standby", "complete", "cancelled", "error"}
NOTE = (
    "Klipper has no reel reader: assign the spool you load. Each print's filament "
    "use is charged to it when the print ends."
)
NOTE_SPOOLMAN = (
    "Moonraker reports this spool's use to Spoolman, and ReSpool reads it back from "
    "Spoolman, so prints are not charged twice here."
)


def printing_state(value: str | None) -> bool | None:
    """Return True while printing, False when not, None when unknown."""
    if value in PRINTING:
        return True
    if value in NOT_PRINTING:
        return False
    return None


class MoonrakerAdapter(EntityAdapter):
    """One active spool per Klipper printer, charged from each print's filament used."""

    key = ADAPTER_MOONRAKER
    name = "Moonraker (Klipper)"
    domain = DOMAIN
    support = SUPPORT_SOURCE

    def __init__(self, hass, manager) -> None:
        """Initialise the adapter."""
        super().__init__(hass, manager)
        self.meters: dict[str, UsageMeter] = {}

    def classify(
        self, entry: er.RegistryEntry, device: dr.DeviceEntry | None
    ) -> tuple[tuple[Any, ...], str] | None:
        """Recognise the print state, filament used and Spoolman sensors."""
        if entry.domain != "sensor" or entry.device_id is None:
            return None
        unique_id = str(entry.unique_id or "")
        prefix = f"{entry.config_entry_id}_"
        key = unique_id[len(prefix) :] if unique_id.startswith(prefix) else unique_id
        if key not in ROLES:
            # Not under this entry's id (a copied or migrated entity): take the
            # part after the first underscore, as entry ids have none.
            key = unique_id.split("_", 1)[-1]
        role = ROLES.get(key)
        if role is None:
            return None
        return ("printer", entry.device_id), role

    @callback
    def async_shutdown(self) -> None:
        """Stop settle timers too."""
        for meter in self.meters.values():
            meter.async_shutdown()
        super().async_shutdown()

    # ------------------------------------------------------------------ slots

    def _spoolman_spool(self, device_id: str) -> str | None:
        """Return the Spoolman spool id Moonraker reports as active, if any."""
        value = state_value(self.get_state(self.roles(("printer", device_id)).get("spoolman")))
        return value if value and value.isdigit() else None

    def _spoolman_charges(self, device_id: str) -> bool:
        """Return True when ReSpool reads this printer's use of the bound spool from Spoolman.

        Only with "Read usage from Spoolman" on. With it off ReSpool counts the
        print itself, and Spoolman's figure is replaced by ReSpool's.
        """
        if not self.manager.spoolman_reads_usage:
            return False
        reported = self._spoolman_spool(device_id)
        spool = self.manager.registry.spool_in_slot(active_slot_id(self.key, device_id))
        if reported is None or spool is None:
            return False
        return (spool.record.get("aliases") or {}).get("spoolman_id") == reported

    def slots(self) -> list[Slot]:
        """Return one active slot per printer that reports filament used."""
        out = []
        for group in self.groups():
            device_id = group[1]
            if "used" not in self.roles(group):
                continue
            note = NOTE_SPOOLMAN if self._spoolman_charges(device_id) else NOTE
            out.append(
                self.active_slot(
                    device_id,
                    device_label(self.device(device_id)),
                    write_note=note,
                    context={"spoolman_spool_id": self._spoolman_spool(device_id)},
                )
            )
        return out

    # ------------------------------------------------------------ consumption

    def usage_live(self, slot_id: str) -> bool:
        """Behind while the filament used or the print state is unavailable."""
        return self.reporting(("printer", slot_id.split(":")[1]), "used", "state")

    def reel_leaves(self, slot_id: str, spool_id: str, late: bool) -> bool:
        """Charge the reel what the open print was seen to use."""
        if (meter := self.meters.get(slot_id.split(":")[1])) is not None:
            meter.release()
        return True

    def _meter(self, device_id: str) -> UsageMeter:
        meter = self.meters.get(device_id)
        if meter is None:

            def charge(length_mm: float) -> None:
                self._charge(device_id, length_mm)

            meter = UsageMeter(
                self,
                device_id,
                per_print=True,
                charge=charge,
                slot_id=active_slot_id(self.key, device_id),
            )
            self.meters[device_id] = meter
        return meter

    def _charge(self, device_id: str, length_mm: float) -> None:
        slot_id = active_slot_id(self.key, device_id)
        if self._spoolman_charges(device_id):
            LOGGER.debug(
                "%.0f mm used on %s; Spoolman counts it already, so ReSpool reads it from there",
                length_mm,
                slot_id,
            )
            return
        self.manager.charge_slot_length(slot_id, length_mm, SOURCE_PRINT)

    @staticmethod
    def _used_mm(state: State | None) -> float | None:
        value = to_float(state_value(state))
        if value is None or state is None:
            return None
        return to_canonical(value, state.attributes.get(ATTR_UNIT_OF_MEASUREMENT), "length", "m")

    def on_discovered(self) -> None:
        """Catch up on prints that went on, or ended, while ReSpool was not running."""
        for group in self.groups():
            roles = self.roles(group)
            if "used" not in roles:
                continue
            self._meter(group[1]).resume(
                self._used_mm(self.get_state(roles["used"])),
                printing_state(state_value(self.get_state(roles.get("state")))),
            )

    def on_state_change(
        self, tracked: Tracked, old_state: State | None, new_state: State | None
    ) -> None:
        """Collect each print's filament used and charge it when the print ends."""
        device_id = tracked.group[1]
        if "used" not in self.roles(tracked.group):
            return
        meter = self._meter(device_id)
        if tracked.role == "used":
            meter.reading(self._used_mm(new_state))
        elif tracked.role == "state":
            meter.printing(printing_state(state_value(new_state)))

    def diagnostics(self) -> dict[str, Any]:
        """Return adapter details, with each printer's open print."""
        return super().diagnostics() | {
            "meters": {key: meter.data for key, meter in self.meters.items()}
        }
