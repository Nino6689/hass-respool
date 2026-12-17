"""Creality CFS adapter (integration domain `ha_creality_ws`, 3dg1luk43/ha_creality_ws).

Shapes relied on, read from 3dg1luk43/ha_creality_ws main at
58c00818e8303a0d636bd05929cad215aed9ccb3 (= release v0.9.10). Not verified
on a printer.

* Three sensors per CFS slot, unique_id
  `{host}-cfs_box_{box_id}_slot_{slot_id}_{filament|color|percent}` with a
  0-based `slot_id` (entity.py#L24, sensor.py#L802-861). External spool:
  `{host}-cfs_external_{filament|color|percent}` (sensor.py#L864-928). All on
  the printer device.
* Attributes on each (sensor.py#L760-799): `vendor`, `type`, `name`,
  `color_hex` (#rrggbb), `rfid`, `spool_key`, `state`, `selected`, `box_id`,
  `slot_id`, `min_temp`, `max_temp`. The percent entity's state is the
  printer's remaining estimate. `spool_key` and `rfid` identify a material,
  not a reel, so they are never used as an alias.
* `{host}-used_material_length` (cm, per job; sensor.py#L441-460) and
  `{host}-active_filament_slot` (`box_{id}_slot_{n}` with n 1-based, or
  `external`; sensor.py#L930-980).
* Action `ha_creality_ws.set_cfs_material` with `device_id`, `box_id`,
  `slot_id` (0-3), `type`, optional `name`, `vendor`, `color` (#rrggbb),
  `min_temp`, `max_temp` (services.yaml#L17-94). Refused while printing.
"""

from __future__ import annotations

import re
from typing import Any

from homeassistant.core import State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
import voluptuous as vol

from ..const import ADAPTER_CREALITY
from ..models import Slot, SpoolEntry, to_float
from .base import EntityAdapter, Tracked, WriteError, device_label, state_value
from .common import hex6, material_base, mm_to_grams

DOMAIN = "ha_creality_ws"
SLOT_RE = re.compile(r"cfs_box_(\d+)_slot_(\d+)_(filament|color|percent)$")
EXT_RE = re.compile(r"cfs_external_(filament|color|percent)$")
ACTIVE_RE = re.compile(r"^box_(\d+)_slot_(\d+)$")
WRITE_NOTE = "Unverified on a printer. Creality refuses slot changes while printing."


class CrealityAdapter(EntityAdapter):
    """CFS slots from ha_creality_ws."""

    key = ADAPTER_CREALITY
    name = "Creality"
    domain = DOMAIN

    def classify(
        self, entry: er.RegistryEntry, device: dr.DeviceEntry | None
    ) -> tuple[tuple[Any, ...], str] | None:
        """Recognise CFS slot sensors and the job sensors used for consumption."""
        if entry.domain != "sensor" or entry.device_id is None:
            return None
        unique_id = str(entry.unique_id or "")
        if match := SLOT_RE.search(unique_id):
            group = ("slot", entry.device_id, "cfs", int(match.group(1)), int(match.group(2)))
            return group, match.group(3)
        if match := EXT_RE.search(unique_id):
            return ("slot", entry.device_id, "ext", 0, 0), match.group(1)
        if unique_id.endswith("-used_material_length"):
            return ("printer", entry.device_id), "length"
        if unique_id.endswith("-active_filament_slot"):
            return ("printer", entry.device_id), "active"
        return None

    @staticmethod
    def _slot_id(group: tuple[Any, ...]) -> str:
        _, device_id, kind, box_id, slot_id = group
        return f"{ADAPTER_CREALITY}:{device_id}:{kind}:{box_id}:{slot_id}"

    def slots(self) -> list[Slot]:
        """Return a slot per CFS slot and the external holder."""
        out = []
        for group in self.groups():
            if group[0] != "slot":
                continue
            roles = self.roles(group)
            _, device_id, kind, box_id, slot_index = group
            states = {role: self.get_state(t) for role, t in roles.items()}
            attrs: dict[str, Any] = {}
            for state in states.values():
                if state is not None and state.attributes:
                    attrs = dict(state.attributes)
                    break
            available = any(state_value(s) is not None for s in states.values())
            material = attrs.get("type") or None
            loaded: bool | None = bool(material) if available else None
            percent = to_float(state_value(states.get("percent")))
            if kind == "ext":
                unit, label = "External spool", "External spool"
            else:
                unit = f"CFS {box_id}"
                label = f"{unit} · Slot {slot_index + 1}"
            if not self.allow_writes:
                can_write, note = False, "Printer writes are turned off in ReSpool's options."
            elif not self.hass.services.has_service(DOMAIN, "set_cfs_material"):
                can_write, note = (
                    False,
                    "The Creality integration offers no set_cfs_material action.",
                )
            else:
                can_write, note = True, WRITE_NOTE
            out.append(
                Slot(
                    slot_id=self._slot_id(group),
                    adapter=self.key,
                    printer=device_label(self.device(device_id)),
                    unit=unit,
                    label=label,
                    loaded=loaded,
                    material=material if loaded else None,
                    color_hex=hex6(attrs.get("color_hex")) if loaded else None,
                    reported_remaining_pct=percent if loaded and percent is not None else None,
                    printer_key={},
                    can_write=can_write,
                    write_note=note,
                    context={
                        "device_id": device_id,
                        "box_id": int(attrs.get("box_id", box_id)),
                        "slot_index": int(attrs.get("slot_id", slot_index)),
                    },
                )
            )
        return out

    # ------------------------------------------------------------ consumption

    def _active_slot_id(self, device_id: str) -> str | None:
        active = self.roles(("printer", device_id)).get("active")
        value = state_value(self.get_state(active))
        if value is None:
            return None
        if value == "external":
            return self._slot_id(("slot", device_id, "ext", 0, 0))
        if match := ACTIVE_RE.match(value):
            return self._slot_id(
                ("slot", device_id, "cfs", int(match.group(1)), int(match.group(2)) - 1)
            )
        return None

    def on_state_change(
        self, tracked: Tracked, old_state: State | None, new_state: State | None
    ) -> None:
        """Charge measured length to the active slot, else percent drops."""
        device_id = tracked.group[1]
        printer_roles = self.roles(("printer", device_id))
        length_mode = "length" in printer_roles and "active" in printer_roles
        if tracked.role == "length":
            old = to_float(state_value(old_state))
            new = to_float(state_value(new_state))
            if old is None or new is None or new <= old:
                return
            slot_id = self._active_slot_id(device_id)
            if slot_id is None:
                return
            spool = self.manager.registry.spool_in_slot(slot_id)
            if spool is None:
                return
            grams = mm_to_grams((new - old) * 10.0, spool)
            self.manager.charge_slot(slot_id, grams, self.key)
            return
        if tracked.role == "percent" and not length_mode:
            old = to_float(state_value(old_state))
            new = to_float(state_value(new_state))
            if old is None or new is None or new >= old or new < 0 or old > 100:
                return
            if (old_state and new_state) and old_state.attributes.get(
                "spool_key"
            ) != new_state.attributes.get("spool_key"):
                return
            self.manager.charge_slot_fraction(
                self._slot_id(tracked.group), (old - new) / 100.0, self.key
            )

    # ---------------------------------------------------------------- writes

    async def async_write_slot(self, slot: Slot, spool: SpoolEntry) -> str | None:
        """Set the CFS slot's material through set_cfs_material."""
        if not self.hass.services.has_service(DOMAIN, "set_cfs_material"):
            raise WriteError("The Creality integration has no set_cfs_material action.")
        material = spool.record.get("material")
        if not material_base(material):
            raise WriteError("The spool has no material to send.")
        data: dict[str, Any] = {
            "device_id": slot.context["device_id"],
            "box_id": slot.context["box_id"],
            "slot_id": slot.context["slot_index"],
            "type": material,
        }
        if spool.record.get("brand"):
            data["vendor"] = spool.record["brand"]
        if spool.record.get("name"):
            data["name"] = spool.record["name"]
        if spool.record.get("color_hex"):
            data["color"] = spool.record["color_hex"].lower()
        if (low := to_float(spool.record.get("nozzle_min_c"))) and 150 <= low <= 300:
            data["min_temp"] = int(low)
        if (high := to_float(spool.record.get("nozzle_max_c"))) and 150 <= high <= 350:
            data["max_temp"] = int(high)
        try:
            await self.hass.services.async_call(DOMAIN, "set_cfs_material", data, blocking=True)
        except (HomeAssistantError, vol.Invalid) as err:
            raise WriteError(str(err) or type(err).__name__) from err
        return f"Sent {material} to the CFS slot."
