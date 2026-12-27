"""Base class for slot adapters.

An adapter reads another integration's entities through the entity and device
registries and the state machine. It never talks to a printer itself. Slots
are keyed by registry ids, so renaming an entity never breaks a binding, and
an adapter charges nothing when it can't tell which spool was used.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.event import async_track_state_change_event

from ..const import LOGGER, SUPPORT_SOURCE
from ..models import SLOT_KIND_ACTIVE, Slot, SpoolEntry

if TYPE_CHECKING:
    from ..manager import RespoolManager


class WriteError(Exception):
    """A write to a printer was refused or failed. The message is user-facing."""


@dataclass(frozen=True)
class Tracked:
    """An entity an adapter follows."""

    registry_id: str
    entity_id: str
    role: str
    group: tuple[Any, ...]
    device_id: str | None
    config_entry_id: str | None


def state_value(state: State | None) -> str | None:
    """Return a state string, or None when unavailable or unknown."""
    if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN, ""):
        return None
    return state.state


def active_slot_id(adapter_key: str, key: str) -> str:
    """Return the slot id of an active-spool slot (contract 4.1)."""
    return f"{adapter_key}:{key}:active:0:0"


def device_label(device: dr.DeviceEntry | None) -> str | None:
    """Return the name a user sees for a device."""
    if device is None:
        return None
    return device.name_by_user or device.name


class Adapter:
    """A slot source. Subclasses describe one printer integration."""

    key: str = ""
    name: str = ""
    domain: str | None = None
    # How far the adapter has been checked (contract section 3): "verified" on a
    # real printer, "source" from the integration's source code, "manual" when
    # the user picks the entities or supplies the figures.
    support: str = SUPPORT_SOURCE

    def __init__(self, hass: HomeAssistant, manager: RespoolManager) -> None:
        """Initialise the adapter."""
        self.hass = hass
        self.manager = manager

    @property
    def ready(self) -> bool:
        """Return True when the integration this adapter reads is loaded."""
        return self.domain is None or self.domain in self.hass.config.components

    @property
    def allow_writes(self) -> bool:
        """Return True when the user lets ReSpool write to printers."""
        return self.manager.allow_writes

    @property
    def state(self) -> dict[str, Any]:
        """Return this adapter's persisted state."""
        return self.manager.registry.adapter_state.setdefault(self.key, {})

    def save_state(self) -> None:
        """Persist adapter state soon."""
        self.manager.registry.async_schedule_save()

    async def async_setup(self) -> None:
        """Start following entities."""

    @callback
    def async_shutdown(self) -> None:
        """Stop following entities."""

    def slots(self) -> list[Slot]:
        """Return the slots this adapter can see."""
        return []

    def active_slot(
        self,
        key: str,
        printer: str | None,
        *,
        write_note: str,
        context: dict[str, Any] | None = None,
    ) -> Slot:
        """Return the active-spool slot of a printer (contract 4.1).

        `key` is the printer's device id (or another stable registry key).
        The manager fills in `loaded` from the binding and never releases it.
        """
        printer_name = printer or self.name
        return Slot(
            slot_id=active_slot_id(self.key, key),
            adapter=self.key,
            printer=printer_name,
            unit=None,
            label=f"{printer_name} · Active spool",
            loaded=None,
            kind=SLOT_KIND_ACTIVE,
            can_write=False,
            write_note=write_note,
            context=context or {},
        )

    def usage_live(self, slot_id: str) -> bool:
        """Return False while the figures a slot is charged from may be behind.

        That is while the printer can't be reached: usage from before then may
        still be reported when it is back.
        """
        return True

    def reel_leaves(self, slot_id: str, spool_id: str, late: bool) -> bool:
        """React to a reel leaving a slot, perhaps in the middle of a print.

        Called while the reel is still bound, so usage already read can be
        charged to it. `late` says the slot's figures are behind; then return
        True to have what it reports next kept from the next reel, or False
        when the adapter noted the swap itself.
        """
        return True

    async def async_write_slot(self, slot: Slot, spool: SpoolEntry) -> str | None:
        """Write a spool's material and colour to a printer slot.

        Returns a short note on success, raises WriteError on failure.
        """
        raise WriteError("This printer has no slot write action.")

    async def async_spool_bound(self, slot: Slot, spool: SpoolEntry, source: str) -> None:
        """React to a spool being bound to one of this adapter's slots."""

    def diagnostics(self) -> dict[str, Any]:
        """Return adapter details for diagnostics."""
        return {"ready": self.ready, "slots": len(self.slots())}


class EntityAdapter(Adapter):
    """Adapter that discovers another integration's entities by registry data."""

    def __init__(self, hass: HomeAssistant, manager: RespoolManager) -> None:
        """Initialise the adapter."""
        super().__init__(hass, manager)
        self.tracked: dict[str, Tracked] = {}
        # Several roles may read one entity (e.g. material and colour).
        self._by_entity_id: dict[str, list[Tracked]] = {}
        self._unsubs: list[Callable[[], None]] = []
        self._state_unsub: Callable[[], None] | None = None
        self._debouncer = Debouncer(
            hass, LOGGER, cooldown=1.0, immediate=False, function=self._async_rediscover
        )

    # ---------------------------------------------------------------- discovery

    def classify(
        self, entry: er.RegistryEntry, device: dr.DeviceEntry | None
    ) -> tuple[tuple[Any, ...], str] | None:
        """Return (group, role) for an entity this adapter follows, else None."""
        raise NotImplementedError

    def wants(self, entry: er.RegistryEntry) -> bool:
        """Return True for a registry entry this adapter looks at (by platform)."""
        return entry.platform == self.domain

    def claims(self, entry: er.RegistryEntry, device: dr.DeviceEntry | None) -> bool:
        """Return True when this adapter reads the entity.

        Other adapters ask this so that no entity is read by two adapters:
        the adapter listed first in ADAPTER_CLASSES keeps it.
        """
        return (
            entry.disabled_by is None
            and self.wants(entry)
            and self.classify(entry, device) is not None
        )

    def claimed_elsewhere(
        self, entry: er.RegistryEntry, device: dr.DeviceEntry | None
    ) -> Adapter | None:
        """Return the earlier adapter that reads this entity, if any."""
        for adapter in self.manager.adapters.values():
            if adapter is self:
                return None
            if isinstance(adapter, EntityAdapter) and adapter.claims(entry, device):
                return adapter
        return None

    async def async_setup(self) -> None:
        """Discover entities and follow registry changes."""
        self._unsubs.append(
            self.hass.bus.async_listen(er.EVENT_ENTITY_REGISTRY_UPDATED, self._registry_changed)
        )
        self._unsubs.append(
            self.hass.bus.async_listen(dr.EVENT_DEVICE_REGISTRY_UPDATED, self._registry_changed)
        )
        self.discover()

    @callback
    def async_shutdown(self) -> None:
        """Stop following entities."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        if self._state_unsub:
            self._state_unsub()
            self._state_unsub = None
        self._debouncer.async_shutdown()

    @callback
    def _registry_changed(self, event: Event[Any]) -> None:
        self._debouncer.async_schedule_call()

    async def _async_rediscover(self) -> None:
        if self.discover():
            self.manager.async_slots_changed()

    @callback
    def discover(self) -> bool:
        """Rebuild the tracked entity set. Returns True when it changed."""
        tracked = self.collect()
        if tracked == self.tracked:
            return False
        self.tracked = tracked
        by_entity_id: dict[str, list[Tracked]] = {}
        for item in tracked.values():
            by_entity_id.setdefault(item.entity_id, []).append(item)
        self._by_entity_id = by_entity_id
        if self._state_unsub:
            self._state_unsub()
            self._state_unsub = None
        if self._by_entity_id:
            self._state_unsub = async_track_state_change_event(
                self.hass, list(self._by_entity_id), self._state_changed
            )
        self.on_discovered()
        return True

    def collect(self) -> dict[str, Tracked]:
        """Return the entities to follow, keyed by a stable id."""
        ent_reg = er.async_get(self.hass)
        dev_reg = dr.async_get(self.hass)
        tracked: dict[str, Tracked] = {}
        for entry in list(ent_reg.entities.values()):
            if not self.wants(entry) or entry.disabled_by is not None:
                continue
            device = dev_reg.async_get(entry.device_id) if entry.device_id else None
            result = self.classify(entry, device)
            if result is None:
                continue
            group, role = result
            tracked[entry.id] = Tracked(
                registry_id=entry.id,
                entity_id=entry.entity_id,
                role=role,
                group=group,
                device_id=entry.device_id,
                config_entry_id=entry.config_entry_id,
            )
        return tracked

    def on_discovered(self) -> None:
        """Hook after the tracked set changed (seed counters and the like)."""

    # ----------------------------------------------------------------- states

    @callback
    def _state_changed(self, event: Event[EventStateChangedData]) -> None:
        readers = self._by_entity_id.get(event.data["entity_id"])
        if not readers:
            return
        for tracked in readers:
            try:
                self.on_state_change(tracked, event.data["old_state"], event.data["new_state"])
            except Exception:  # noqa: BLE001 - one bad state must not stop tracking
                LOGGER.exception("ReSpool %s adapter failed on %s", self.key, tracked.entity_id)
        self.manager.async_slots_changed()

    def on_state_change(
        self, tracked: Tracked, old_state: State | None, new_state: State | None
    ) -> None:
        """Handle a state change of a tracked entity (consumption)."""

    # ---------------------------------------------------------------- helpers

    def roles(self, group: tuple[Any, ...]) -> dict[str, Tracked]:
        """Return the tracked entities of a group, by role."""
        return {t.role: t for t in self.tracked.values() if t.group == group}

    def reporting(self, group: tuple[Any, ...], *names: str) -> bool:
        """Return True when every one of these roles that is followed has a value."""
        roles = self.roles(group)
        return all(
            state_value(self.get_state(roles[name])) is not None for name in names if name in roles
        )

    def groups(self) -> list[tuple[Any, ...]]:
        """Return the groups in a stable order."""
        return sorted({t.group for t in self.tracked.values()}, key=repr)

    def get_state(self, tracked: Tracked | None) -> State | None:
        """Return the current state of a tracked entity."""
        if tracked is None:
            return None
        return self.hass.states.get(tracked.entity_id)

    def device(self, device_id: str | None) -> dr.DeviceEntry | None:
        """Return a device registry entry."""
        if not device_id:
            return None
        return dr.async_get(self.hass).async_get(device_id)

    def printer_device(self, device_id: str | None) -> dr.DeviceEntry | None:
        """Return the printer device: the parent of a unit device, else the device itself."""
        device = self.device(device_id)
        if device is not None and device.via_device_id:
            parent = self.device(device.via_device_id)
            if parent is not None:
                return parent
        return device

    def counter(self, name: str, registry_id: str) -> float | None:
        """Return a persisted counter value."""
        value = self.state.setdefault(name, {}).get(registry_id)
        return float(value) if value is not None else None

    def set_counter(self, name: str, registry_id: str, value: float | None) -> None:
        """Persist a counter value."""
        bucket = self.state.setdefault(name, {})
        if value is None:
            bucket.pop(registry_id, None)
        else:
            bucket[registry_id] = value
        self.save_state()

    def write_refused(self, printer: str | None, error: str) -> None:
        """Report a refused write as a repair issue."""
        self.manager.async_write_refused(self, printer, error)

    def write_ok(self) -> None:
        """Clear a refused-write repair issue after a good write."""
        self.manager.async_write_ok(self)
