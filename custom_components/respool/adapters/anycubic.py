"""Anycubic ACE adapter (integration domain `anycubic_cloud`).

Interface, as published by the Anycubic Cloud & LAN integration
(Nino6689/hass-anycubic, read at 4759c32; only entity keys, attributes and
services.yaml were consulted, no code was taken from that GPL project):

* sensor `ace_slot_N` (N = 1-4 first ACE, 5-8 second ACE), state = material,
  attributes `slot`, `sku`, `color_hex`, `colors_hex`, `spool_loaded`,
  `status`, `consumables_percent`.
* sensor `ace_slot_N_filament_used`: grams charged to the reel in the slot,
  total increasing. It belongs to the reel: another reel starts at 0, or at
  its own total when the integration knows it. Disabled by default.
* sensor `ace_slot_N_filament_remaining`: grams left by the integration's
  estimate. Disabled by default.
* number `ace_slot_N_spool_weight`: the reel's start weight in grams.
* On the printer: binary_sensor `job_in_progress` (also on while paused) and
  sensor `job_filament_used`, the length extruded so far in millimetres. On
  each ACE, sensor `ace_loaded_slot`, 1-4 (second ACE: `secondary_…`): the
  slot that feeds. `filament_used` steps once, when the print ends.
* binary_sensor `printer_online`, on the printer. A printer in the cloud keeps
  its last figures while it is offline.
* sensor `ace_spools` (second ACE: `secondary_ace_spools`): `active` while the
  ACE reports its slots, empty ones included. An ACE can be away while its
  printer is on (a firmware update, the minutes after a restart); its slots
  have no value then, just like an empty slot of an ACE that is there.
* unique_id `<machine mac>-<key>`; translation_key = key. ACE entities sit
  on an ACE device whose `via_device` is the printer.
* actions `anycubic_cloud.multi_color_box_set_slot_<material>` with
  `config_entry`, `device_id` (printer), `box_id` (0-1), `slot_number` (1-4),
  `slot_color_red/green/blue`.

ReSpool writes `<BASE>-<UID6>` into the ACE tag's SKU, which the integration
reports as the slot's `sku`; that matches the spool alias `anycubic_sku`.
"""

from __future__ import annotations

import re
import time
from typing import Any

from homeassistant.core import State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
import voluptuous as vol

from ..const import ADAPTER_ANYCUBIC, LOGGER, SUPPORT_VERIFIED
from ..models import Slot, SpoolEntry, to_float
from .base import EntityAdapter, Tracked, WriteError, device_label, state_value
from .common import hex6, material_base, rgb
from .shares import PrintShares

DOMAIN = "anycubic_cloud"
SLOTS_PER_ACE = 4
ONLINE_KEY = "printer_online"
# The sensors that say whether an ACE reports its slots, by unit.
UNIT_KEYS = {"ace_spools": 0, "secondary_ace_spools": 1}
UNIT_REPORTING = "active"
LOADED_KEYS = {"ace_loaded_slot": 0, "secondary_ace_loaded_slot": 1}
KEY_RE = re.compile(r"(?:^|-)ace_slot_(\d+)(?:_(filament_used|filament_remaining|spool_weight))?$")
ROLE_BY_SUFFIX = {
    None: ("sensor", "slot"),
    "filament_used": ("sensor", "used"),
    "filament_remaining": ("sensor", "remaining"),
    "spool_weight": ("number", "weight"),
}
# Anycubic's slot actions, by base material (see services.yaml).
SLOT_ACTIONS = ("pla_se", "pacf", "petg", "hips", "pla", "abs", "asa", "pc", "pa")
# A remaining-weight change this soon after the spool weight changed is a
# re-base, not consumption.
REBASE_SECONDS = 20.0

COUNTER_USED = "used"


def slot_action_for(material: str | None) -> str | None:
    """Return the Anycubic slot action suffix for a material, if there is one."""
    base = material_base(material)
    if not base:
        return None
    if base in ("PLASE",):
        return "pla_se"
    if base.startswith("PACF") or base in ("PA12CF", "PAHTCF", "PA6CF"):
        return "pacf"
    if base.startswith("PETG") or base == "PET":
        return "petg"
    if base.startswith("PLA"):
        return "pla"
    for suffix in ("abs", "asa", "hips", "pc"):
        if base == suffix.upper():
            return suffix
    if base in ("PA", "PA6", "PA12", "NYLON"):
        return "pa"
    return None


class AnycubicAdapter(EntityAdapter):
    """ACE slots from the Anycubic integration."""

    key = ADAPTER_ANYCUBIC
    support = SUPPORT_VERIFIED
    name = "Anycubic"
    domain = DOMAIN

    def __init__(self, hass, manager) -> None:
        """Initialise the adapter."""
        super().__init__(hass, manager)
        # group -> monotonic time of the last spool-weight change.
        self._rebase_until: dict[tuple[Any, ...], float] = {}

    def classify(
        self, entry: er.RegistryEntry, device: dr.DeviceEntry | None
    ) -> tuple[tuple[Any, ...], str] | None:
        """Recognise ACE slot entities by translation key, else by unique_id."""
        name = entry.translation_key or str(entry.unique_id or "").rsplit("-", 1)[-1]
        if entry.domain == "binary_sensor":
            role = {ONLINE_KEY: "online", "job_in_progress": "job"}.get(name)
            if role is None or entry.device_id is None:
                return None
            return ("printer", entry.device_id), role
        printer_id = device.via_device_id if device and device.via_device_id else entry.device_id
        if printer_id is None:
            return None
        if entry.domain == "sensor" and name in UNIT_KEYS:
            return ("unit", printer_id, UNIT_KEYS[name]), "reporting"
        if entry.domain == "sensor" and name in LOADED_KEYS:
            return ("unit", printer_id, LOADED_KEYS[name]), "loaded"
        if entry.domain == "sensor" and name == "job_filament_used":
            return ("printer", printer_id), "length"
        match = None
        if entry.translation_key:
            match = KEY_RE.search(entry.translation_key)
        if match is None and entry.unique_id:
            match = KEY_RE.search(str(entry.unique_id))
        if match is None:
            return None
        domain, role = ROLE_BY_SUFFIX[match.group(2)]
        if entry.domain != domain:
            return None
        number = int(match.group(1))
        if number < 1:
            return None
        return ("ace", printer_id, number), role

    # ------------------------------------------------------------------ slots

    @staticmethod
    def _position(number: int) -> tuple[int, int]:
        return (number - 1) // SLOTS_PER_ACE, (number - 1) % SLOTS_PER_ACE

    def slots(self) -> list[Slot]:
        """Return one slot per ACE slot sensor."""
        out = []
        has_action = any(
            self.hass.services.has_service(DOMAIN, f"multi_color_box_set_slot_{a}")
            for a in SLOT_ACTIONS
        )
        for group in self.groups():
            roles = self.roles(group)
            slot_tracked = roles.get("slot")
            if slot_tracked is None:
                continue
            _, printer_id, number = group
            unit_index, slot_index = self._position(number)
            printer = self.device(printer_id)
            unit_device = self.device(slot_tracked.device_id)
            model = (
                unit_device.model
                if unit_device is not None and unit_device.id != printer_id and unit_device.model
                else "ACE"
            )
            unit = model if unit_index == 0 else f"{model} {unit_index + 1}"
            state = self.get_state(slot_tracked)
            attrs = state.attributes if state is not None else {}
            available = state_value(state) is not None
            loaded = attrs.get("spool_loaded") if available else None
            sku = attrs.get("sku") if available else None
            if available and not isinstance(loaded, bool):
                loaded = None
            remaining_g = (
                to_float(state_value(self.get_state(roles.get("remaining"))))
                if available and loaded is not False
                else None
            )
            if not self.allow_writes:
                can_write, note = False, "Printer writes are turned off in ReSpool's options."
            elif not has_action:
                can_write, note = False, "The Anycubic integration offers no slot action."
            else:
                can_write = True
                note = (
                    "Sets material and colour through the Anycubic integration and "
                    "copies the spool's full weight to the slot's spool weight."
                )
            out.append(
                Slot(
                    slot_id=f"{self.key}:{printer_id}:ace:{unit_index}:{slot_index}",
                    adapter=self.key,
                    printer=device_label(printer),
                    unit=unit,
                    label=f"{unit} · Slot {slot_index + 1}",
                    loaded=loaded,
                    material=state_value(state) if available else None,
                    color_hex=hex6(attrs.get("color_hex")) if available else None,
                    reported_remaining_pct=to_float(attrs.get("consumables_percent"))
                    if available
                    else None,
                    reported_remaining_g=remaining_g,
                    printer_key={"anycubic_sku": str(sku)} if sku else {},
                    can_write=can_write,
                    write_note=note,
                    context={
                        "group": group,
                        "printer_device_id": printer_id,
                        "config_entry_id": slot_tracked.config_entry_id,
                        "box_id": unit_index,
                        "slot_number": slot_index + 1,
                        "weight_entity": roles["weight"].entity_id if "weight" in roles else None,
                        "consumption": "filament_used"
                        if "used" in roles
                        else "filament_remaining"
                        if "remaining" in roles
                        else None,
                    },
                )
            )
        return out

    def slot_id_for(self, group: tuple[Any, ...]) -> str:
        """Return the slot id of a group."""
        _, printer_id, number = group
        unit_index, slot_index = self._position(number)
        return f"{self.key}:{printer_id}:ace:{unit_index}:{slot_index}"

    # ------------------------------------------------------------ consumption

    def usage_live(self, slot_id: str) -> bool:
        """Behind while the printer or its ACE is away; without those sensors, with no figure."""
        _, printer_id, _, unit_index, slot_index = slot_id.split(":")
        online = self.roles(("printer", printer_id)).get("online")
        if online is not None and state_value(self.get_state(online)) != "on":
            return False
        unit = self.roles(("unit", printer_id, int(unit_index))).get("reporting")
        if unit is not None:
            return state_value(self.get_state(unit)) == UNIT_REPORTING
        if online is not None:
            return True
        number = int(unit_index) * SLOTS_PER_ACE + int(slot_index) + 1
        roles = self.roles(("ace", printer_id, number))
        figure = roles.get("used") or roles.get("remaining")
        return figure is None or state_value(self.get_state(figure)) is not None

    def _charge(self, tracked: Tracked, grams: float, *, refilled: bool = False) -> None:
        """Charge a change of a reel's figure, unless it is another reel's figure.

        `refilled` says the slot was empty before this reading.
        """
        slot_id = self.slot_id_for(tracked.group)
        if refilled or self.manager.reports_other_reel(slot_id):
            LOGGER.debug("%s now counts another reel; charged nothing", tracked.entity_id)
            return
        if PrintShares(self, tracked.group[1]).noted(slot_id):
            # Reels were swapped during the print. Its final length may be
            # written just after this figure, in the same update: wait for it.
            self.hass.loop.call_soon(self._charge_split, slot_id, grams)
            return
        self.manager.charge_slot(slot_id, grams, self.key)

    @callback
    def _charge_split(self, slot_id: str, grams: float) -> None:
        """Divide a finished print between the reels its slot held."""
        shares = PrintShares(self, slot_id.split(":")[1]).split(slot_id)
        self.manager.charge_shares(slot_id, grams, self.key, shares)

    def _length(self, printer_id: str) -> float | None:
        return to_float(
            state_value(self.get_state(self.roles(("printer", printer_id)).get("length")))
        )

    def _feeding(self, printer_id: str) -> str | None:
        """Return the slot that is feeding, when exactly one ACE says so."""
        slots = []
        for unit in LOADED_KEYS.values():
            loaded = self.roles(("unit", printer_id, unit)).get("loaded")
            number = to_float(state_value(self.get_state(loaded)))
            if number is not None and number >= 1:
                index = (int(number) - 1) % SLOTS_PER_ACE
                slots.append(f"{self.key}:{printer_id}:ace:{unit}:{index}")
        return slots[0] if len(slots) == 1 else None

    def _follow_length(self, printer_id: str) -> None:
        PrintShares(self, printer_id).reached(self._length(printer_id), self._feeding(printer_id))

    def _follow_job(self, printer_id: str, job: str | None, was: str | None = None) -> None:
        """Follow whether a print is on; unknown while the printer is away."""
        if job is None:
            return
        shares = PrintShares(self, printer_id)
        if job == "on" and was == "off" and self._length(printer_id) is None:
            # A new print without a length yet; else its length falling back tells.
            shares.start()
        shares.data["printing"] = job == "on"
        self.save_state()

    def reel_leaves(self, slot_id: str, spool_id: str, late: bool) -> bool:
        """Note how far the print had got: all its grams arrive at once, at the end."""
        shares = PrintShares(self, slot_id.split(":")[1])
        if not shares.data.get("printing"):
            return True
        shares.leaves(slot_id, spool_id, late)
        return False

    @callback
    def _slot_emptied(self, group: tuple[Any, ...]) -> None:
        """Note when a slot runs empty during a print: its reel may be unassigned much later."""
        slot_id = self.slot_id_for(group)
        shares = PrintShares(self, group[1])
        if (
            shares.data.get("printing")
            and state_value(self.get_state(self.roles(group).get("slot"))) is None
            and self.usage_live(slot_id)
        ):
            shares.emptied(slot_id)

    def on_discovered(self) -> None:
        """Seed the used counters; charge what was used while ReSpool was not running."""
        for printer_id in {group[1] for group in self.groups() if group[0] == "printer"}:
            job = self.roles(("printer", printer_id)).get("job")
            self._follow_job(printer_id, state_value(self.get_state(job)))
            self._follow_length(printer_id)
        for tracked in self.tracked.values():
            if tracked.role != "used":
                continue
            current = to_float(state_value(self.get_state(tracked)))
            if current is None:
                continue
            previous = self.counter(COUNTER_USED, tracked.registry_id)
            if previous is not None and current > previous:
                self._charge(tracked, current - previous)
            self.set_counter(COUNTER_USED, tracked.registry_id, current)

    def on_state_change(
        self, tracked: Tracked, old_state: State | None, new_state: State | None
    ) -> None:
        """Charge from filament_used, or from drops in filament_remaining."""
        roles = self.roles(tracked.group)
        if tracked.role == "weight":
            self._rebase_until[tracked.group] = time.monotonic() + REBASE_SECONDS
            return
        if tracked.role == "job":
            self._follow_job(tracked.group[1], state_value(new_state), state_value(old_state))
            return
        if tracked.role == "length":
            self._follow_length(tracked.group[1])
            return
        if tracked.role == "slot" and state_value(new_state) is None:
            # Once the whole update is in: the ACE itself may have gone.
            self.hass.loop.call_soon(self._slot_emptied, tracked.group)
            return
        if tracked.role == "used":
            new = to_float(state_value(new_state))
            if new is None:
                return
            previous = self.counter(COUNTER_USED, tracked.registry_id)
            if previous is None:
                previous = to_float(state_value(old_state))
            self.set_counter(COUNTER_USED, tracked.registry_id, new)
            if previous is not None and new > previous:
                # No figure while the printer and its ACE were there: the slot was empty.
                refilled = state_value(old_state) is None and not self.manager.swaps.late(
                    self.slot_id_for(tracked.group)
                )
                self._charge(tracked, new - previous, refilled=refilled)
            return
        if tracked.role == "remaining" and "used" not in roles:
            old = to_float(state_value(old_state))
            new = to_float(state_value(new_state))
            if old is None or new is None or new >= old:
                return
            if time.monotonic() < self._rebase_until.get(tracked.group, 0.0):
                LOGGER.debug(
                    "Anycubic %s: remaining fell after a weight change; re-based", tracked.entity_id
                )
                return
            self._charge(tracked, old - new)

    # ---------------------------------------------------------------- writes

    async def async_write_slot(self, slot: Slot, spool: SpoolEntry) -> str | None:
        """Set the ACE slot's material and colour."""
        action = slot_action_for(spool.record.get("material"))
        if action is None:
            material = spool.record.get("material") or "this material"
            raise WriteError(f"Anycubic has no slot action for {material}.")
        service = f"multi_color_box_set_slot_{action}"
        if not self.hass.services.has_service(DOMAIN, service):
            raise WriteError(f"The Anycubic integration has no {service} action.")
        color = spool.record.get("color_hex")
        if not color:
            raise WriteError("The spool has no colour to send.")
        if (
            slot.material
            and material_base(slot.material) == material_base(spool.record.get("material"))
            and (slot.color_hex or "").upper() == color.upper()
        ):
            return "The slot already shows this material and colour."
        red, green, blue = rgb(color)
        ctx = slot.context
        try:
            await self.hass.services.async_call(
                DOMAIN,
                service,
                {
                    "config_entry": ctx["config_entry_id"],
                    "device_id": ctx["printer_device_id"],
                    "box_id": ctx["box_id"],
                    "slot_number": ctx["slot_number"],
                    "slot_color_red": red,
                    "slot_color_green": green,
                    "slot_color_blue": blue,
                },
                blocking=True,
            )
        except (HomeAssistantError, vol.Invalid) as err:
            raise WriteError(str(err) or type(err).__name__) from err
        return f"Set {action.upper().replace('_', ' ')} and {color} on the slot."

    async def async_spool_bound(self, slot: Slot, spool: SpoolEntry, source: str) -> None:
        """Copy the spool's full weight to the slot's spool weight number.

        Only a weight the spool record has: the number may hold the user's own.
        """
        entity_id = slot.context.get("weight_entity")
        full_g = spool.known_full_g
        if not entity_id or not self.allow_writes or full_g is None:
            return
        current = to_float(state_value(self.hass.states.get(entity_id)))
        if current is None or abs(current - full_g) < 0.5:
            return
        self._rebase_until[slot.context["group"]] = time.monotonic() + REBASE_SECONDS
        try:
            await self.hass.services.async_call(
                "number",
                "set_value",
                {"entity_id": entity_id, "value": full_g},
                blocking=True,
            )
        except (HomeAssistantError, vol.Invalid) as err:
            LOGGER.warning("Could not set %s to %s g: %s", entity_id, full_g, err)
            self.write_refused(slot.printer, f"Setting the spool weight failed: {err}")
            return
        LOGGER.debug("Set %s to %s g for spool %s", entity_id, full_g, spool.id)
