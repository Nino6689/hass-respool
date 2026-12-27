"""Slot-contract adapter: any integration that follows docs/SLOT_CONTRACT.md.

A printer integration marks one sensor per filament slot with the attribute
`respool_slot_contract: 1` and describes the slot in further attributes. This
adapter finds those sensors by the attribute, whatever their platform, groups
them by device and needs no code for the brand. Entities an earlier adapter
reads (a brand adapter, or Moonraker) are left to that adapter, so nothing is
read twice.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT, EVENT_STATE_CHANGED
from homeassistant.core import EventStateChangedData, State, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er

from ..const import ADAPTER_CONTRACT, LOGGER, SUPPORT_SOURCE
from ..models import Slot, normalise_uid, to_float
from ..registry import PRINTER_KEY_SKU, PRINTER_KEY_TAG_UID
from .base import EntityAdapter, Tracked, device_label, state_value
from .common import hex6
from .meter import UsageMeter, to_canonical

ATTR_CONTRACT = "respool_slot_contract"
CONTRACT_VERSION = 1
NOTE = "Reported through the ReSpool slot contract; this integration has no write action here."


def contract_attrs(state: State | None) -> Mapping[str, Any] | None:
    """Return the attributes of a slot-contract entity, or None when it isn't one."""
    if state is None:
        return None
    version = state.attributes.get(ATTR_CONTRACT)
    if isinstance(version, bool) or not isinstance(version, int) or version < CONTRACT_VERSION:
        return None
    slot = state.attributes.get("slot")
    if isinstance(slot, bool) or not isinstance(slot, int) or slot < 0:
        return None
    return state.attributes


class ContractAdapter(EntityAdapter):
    """Slots from any integration that follows the ReSpool slot contract."""

    key = ADAPTER_CONTRACT
    name = "ReSpool slot contract"
    domain = None
    support = SUPPORT_SOURCE

    def __init__(self, hass, manager) -> None:
        """Initialise the adapter."""
        super().__init__(hass, manager)
        self.meters: dict[str, UsageMeter] = {}
        self._slot_entity_ids: set[str] = set()
        # Every sensor carrying the attribute at the last discovery, followed
        # or not (claimed by another adapter, no device, a repeated slot).
        self._marked: set[str] = set()

    # ---------------------------------------------------------------- discovery

    def wants(self, entry: er.RegistryEntry) -> bool:
        """Any platform: the attribute decides."""
        return entry.domain == "sensor"

    def classify(
        self, entry: er.RegistryEntry, device: dr.DeviceEntry | None
    ) -> tuple[tuple[Any, ...], str] | None:
        """Recognise a slot entity by its attributes; it needs a device."""
        if entry.device_id is None:
            return None
        attrs = contract_attrs(self.hass.states.get(entry.entity_id))
        if attrs is None:
            return None
        return ("slot", entry.device_id, attrs["slot"]), "slot"

    async def async_setup(self) -> None:
        """Also rediscover when an entity gains or loses the contract attribute."""
        self._unsubs.append(
            self.hass.bus.async_listen(
                EVENT_STATE_CHANGED, self._membership_changed, event_filter=self._joins_or_leaves
            )
        )
        await super().async_setup()

    @callback
    def _joins_or_leaves(self, event_data: EventStateChangedData) -> bool:
        new_state = event_data["new_state"]
        if new_state is None or new_state.domain != "sensor":
            return False
        marked = contract_attrs(new_state) is not None
        return marked != (event_data["entity_id"] in self._marked)

    @callback
    def _membership_changed(self, _event: Any) -> None:
        self._debouncer.async_schedule_call()

    def collect(self) -> dict[str, Tracked]:
        """Follow slot entities and the used-grams sensors they name."""
        ent_reg = er.async_get(self.hass)
        dev_reg = dr.async_get(self.hass)
        tracked: dict[str, Tracked] = {}
        groups: set[tuple[Any, ...]] = set()
        for entry in sorted(ent_reg.entities.values(), key=lambda e: e.entity_id):
            if not self.wants(entry) or entry.disabled_by is not None:
                continue
            device = dev_reg.async_get(entry.device_id) if entry.device_id else None
            result = self.classify(entry, device)
            if result is None:
                continue
            if (other := self.claimed_elsewhere(entry, device)) is not None:
                LOGGER.debug(
                    "%s follows the slot contract, but %s reads it", entry.entity_id, other
                )
                continue
            group, role = result
            if group in groups:
                LOGGER.warning(
                    "%s repeats slot %s of its device; the slot contract needs unique slots",
                    entry.entity_id,
                    group[2],
                )
                continue
            groups.add(group)
            tracked[entry.id] = Tracked(
                registry_id=entry.id,
                entity_id=entry.entity_id,
                role=role,
                group=group,
                device_id=entry.device_id,
                config_entry_id=entry.config_entry_id,
            )
            used = self._used_entity(self.hass.states.get(entry.entity_id))
            if used is None:
                continue
            used_entry = ent_reg.async_get(used)
            if used_entry is not None:
                used_device = (
                    dev_reg.async_get(used_entry.device_id) if used_entry.device_id else None
                )
                if used_entry.disabled_by is not None or self.claimed_elsewhere(
                    used_entry, used_device
                ):
                    continue
            tracked[f"{entry.id}:used"] = Tracked(
                registry_id=used_entry.id if used_entry is not None else used,
                entity_id=used,
                role="used",
                group=group,
                device_id=entry.device_id,
                config_entry_id=entry.config_entry_id,
            )
        self._slot_entity_ids = {t.entity_id for t in tracked.values() if t.role == "slot"}
        self._marked = {
            state.entity_id
            for state in self.hass.states.async_all("sensor")
            if contract_attrs(state) is not None
        }
        return tracked

    @staticmethod
    def _color(attrs: Mapping[str, Any]) -> str | None:
        if color := hex6(attrs.get("color_hex")):
            return color
        colors = attrs.get("colors_hex")
        return hex6(colors[0]) if isinstance(colors, list) and colors else None

    @staticmethod
    def _used_entity(state: State | None) -> str | None:
        value = state.attributes.get("filament_used_entity") if state is not None else None
        return value if isinstance(value, str) and "." in value else None

    @callback
    def async_shutdown(self) -> None:
        """Stop settle timers too."""
        for meter in self.meters.values():
            meter.async_shutdown()
        super().async_shutdown()

    # ------------------------------------------------------------------ slots

    @staticmethod
    def slot_id_for(group: tuple[Any, ...]) -> str:
        """Return the slot id of a group."""
        _, device_id, number = group
        return f"{ADAPTER_CONTRACT}:{device_id}:slot:0:{number}"

    def slots(self) -> list[Slot]:
        """Return one slot per slot entity."""
        out = []
        for group in self.groups():
            tracked = self.roles(group).get("slot")
            if tracked is None:
                continue
            state = self.get_state(tracked)
            attrs = contract_attrs(state) or {}
            available = state_value(state) is not None
            loaded = attrs.get("loaded") if available else None
            if not isinstance(loaded, bool):
                loaded = None
            show = available and loaded is not False
            device = self.device(tracked.device_id)
            printer = self.printer_device(tracked.device_id)
            unit = attrs.get("unit")
            if not isinstance(unit, str) or not unit:
                unit = device_label(device) if printer is not device else None
            number = group[2]
            key: dict[str, str] = {}
            if show and isinstance(attrs.get("tag_uid"), str) and normalise_uid(attrs["tag_uid"]):
                key[PRINTER_KEY_TAG_UID] = normalise_uid(attrs["tag_uid"])
            if show and isinstance(attrs.get("sku"), str) and attrs["sku"].strip():
                key[PRINTER_KEY_SKU] = attrs["sku"].strip()
            if loaded is None and key:
                # A slot that reports a reel's identity holds that reel.
                loaded = True
            material = attrs.get("material") if show else None
            remaining_pct = to_float(attrs.get("remaining_pct")) if show else None
            remaining_g = to_float(attrs.get("remaining_g")) if show else None
            out.append(
                Slot(
                    slot_id=self.slot_id_for(group),
                    adapter=self.key,
                    printer=device_label(printer),
                    unit=unit,
                    label=f"{unit} · Slot {number}" if unit else f"Slot {number}",
                    loaded=loaded,
                    material=material if isinstance(material, str) and material else None,
                    color_hex=self._color(attrs) if show else None,
                    reported_remaining_pct=remaining_pct
                    if remaining_pct is not None and 0 <= remaining_pct <= 100
                    else None,
                    reported_remaining_g=remaining_g
                    if remaining_g is not None and remaining_g >= 0
                    else None,
                    printer_key=key,
                    can_write=False,
                    write_note=NOTE,
                    context={"entity_id": tracked.entity_id},
                )
            )
        return out

    # ------------------------------------------------------------ consumption

    def usage_live(self, slot_id: str) -> bool:
        """Behind while a slot that has reported grams used reports none."""
        _, device_id, _, _, number = slot_id.split(":")
        group = ("slot", device_id, int(number))
        if "slot" not in self.roles(group):
            return True
        return self._reading(group) is not None or self._meter(group).data.get("last") is None

    def _meter(self, group: tuple[Any, ...]) -> UsageMeter:
        slot_id = self.slot_id_for(group)
        used = self.roles(group).get("used")
        # One meter per figure: switching between the attribute and a named
        # sensor starts afresh instead of charging the difference.
        key = f"{slot_id}@{used.entity_id}" if used is not None else slot_id
        meter = self.meters.get(key)
        if meter is None:

            def charge(grams: float) -> None:
                self.manager.charge_slot(slot_id, grams, self.key)

            meter = UsageMeter(self, key, per_print=False, charge=charge, slot_id=slot_id)
            self.meters[key] = meter
        return meter

    def _reading(self, group: tuple[Any, ...]) -> float | None:
        """Return the slot's cumulative grams used: the named sensor, else the attribute."""
        roles = self.roles(group)
        if "used" in roles:
            state = self.get_state(roles["used"])
            value = to_float(state_value(state))
            if value is None or state is None:
                return None
            return to_canonical(value, state.attributes.get(ATTR_UNIT_OF_MEASUREMENT), "mass", "g")
        state = self.get_state(roles.get("slot"))
        if state_value(state) is None:
            return None
        attrs = contract_attrs(state) or {}
        if self._used_entity(state) is not None:
            return None  # named, but not followed: left to another adapter
        return to_float(attrs.get("filament_used_g"))

    def on_discovered(self) -> None:
        """Charge what was used while ReSpool was not running."""
        for group in self.groups():
            if "slot" in self.roles(group):
                self._meter(group).resume(self._reading(group), None)

    def on_state_change(
        self, tracked: Tracked, old_state: State | None, new_state: State | None
    ) -> None:
        """Charge increases of the slot's grams used; follow a newly named used sensor."""
        if tracked.role == "slot" and self._used_entity(old_state) != self._used_entity(new_state):
            self._debouncer.async_schedule_call()
        if "slot" in self.roles(tracked.group):
            self._meter(tracked.group).reading(self._reading(tracked.group))

    def diagnostics(self) -> dict[str, Any]:
        """Return adapter details."""
        return super().diagnostics() | {
            "entities": sorted(self._slot_entity_ids),
            "meters": {key: meter.data for key, meter in self.meters.items()},
        }
