"""Custom slots: the user describes a slot of any printer with entities they pick.

Each custom slot is a config subentry of the ReSpool entry (Settings →
Devices & services → ReSpool → Add custom slot), so it can be added, edited
and deleted from the UI. Entities are stored by entity registry id where they
have one, so renaming them never breaks the slot.

With a material or loaded entity the slot is an ordinary slot (kind "slot"):
it shows what the printer reports and the binding goes when the reel is taken
out. Without one it is an active spool (contract 4.1) that only the user binds.
A "filament used" entity (mass or length, cumulative or per print) is charged
through a UsageMeter: increases only, resets re-based, unavailable states
skipped. An entity another adapter already reads is left out, so no reading is
charged twice.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT
from homeassistant.core import State, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er

from ..const import (
    ADAPTER_CUSTOM,
    CONF_COLOR_ENTITY,
    CONF_LOADED_ENTITY,
    CONF_MATERIAL_ENTITY,
    CONF_NAME,
    CONF_PRINTING_ENTITY,
    CONF_REMAINING_ENTITY,
    CONF_REMAINING_UNIT,
    CONF_USED_ENTITY,
    CONF_USED_MEASURE,
    CONF_USED_MODE,
    LOGGER,
    MEASURE_LENGTH,
    MODE_PER_PRINT,
    REMAINING_GRAMS,
    SOURCE_PRINT,
    SUBENTRY_CUSTOM_SLOT,
    SUPPORT_MANUAL,
)
from ..models import SLOT_KIND_ACTIVE, SLOT_KIND_SLOT, Slot, to_float
from .base import EntityAdapter, Tracked, active_slot_id, device_label, state_value
from .common import hex6
from .meter import UsageMeter, to_canonical

ROLE_KEYS = {
    "material": CONF_MATERIAL_ENTITY,
    "loaded": CONF_LOADED_ENTITY,
    "color": CONF_COLOR_ENTITY,
    "remaining": CONF_REMAINING_ENTITY,
    "used": CONF_USED_ENTITY,
    "printing": CONF_PRINTING_ENTITY,
}
# A material state that means "nothing loaded".
EMPTY_MATERIAL = {"", "none", "empty", "-", "--", "---", "?", "n/a", "no filament"}
TRUE_STATES = {"on", "true", "yes", "loaded", "present", "detected", "1"}
FALSE_STATES = {"off", "false", "no", "empty", "absent", "not detected", "0", "none"}
# States of a printing entity that mean a print is under way (anything else
# that is available means it is not).
PRINTING_STATES = {
    "on",
    "true",
    "printing",
    "running",
    "busy",
    "paused",
    "pause",
    "pausing",
    "resuming",
    "prepare",
    "preparing",
    "heating",
    "slicing",
    "init",
    "starting",
    "started",
}
NOTE_SLOT = "A custom slot. Assign the reel you load; it is taken out when the slot reports none."
NOTE_ACTIVE = "A custom active spool. Assign the reel you load; the filament used is charged to it."


def slot_kind(data: Mapping[str, Any]) -> str:
    """Return "slot" when a material or loaded entity is configured, else "active"."""
    if data.get(CONF_MATERIAL_ENTITY) or data.get(CONF_LOADED_ENTITY):
        return SLOT_KIND_SLOT
    return SLOT_KIND_ACTIVE


def custom_slot_id(subentry_id: str, kind: str) -> str:
    """Return the slot id of a custom slot."""
    if kind == SLOT_KIND_ACTIVE:
        return active_slot_id(ADAPTER_CUSTOM, subentry_id)
    return f"{ADAPTER_CUSTOM}:{subentry_id}:slot:0:0"


def truth(value: str | None) -> bool | None:
    """Read an on/off style state; None when unknown."""
    if value is None:
        return None
    lowered = value.strip().lower()
    if lowered in TRUE_STATES:
        return True
    if lowered in FALSE_STATES:
        return False
    return None


def printing_value(value: str | None) -> bool | None:
    """Return True while printing, False when not, None when unavailable."""
    if value is None:
        return None
    return value.strip().lower() in PRINTING_STATES


class CustomSlotAdapter(EntityAdapter):
    """Slots the user describes in ReSpool's integration page."""

    key = ADAPTER_CUSTOM
    name = "Custom slots"
    domain = None
    support = SUPPORT_MANUAL

    def __init__(self, hass, manager) -> None:
        """Initialise the adapter."""
        super().__init__(hass, manager)
        self.meters: dict[str, UsageMeter] = {}
        # subentry id -> entities left out because another adapter reads them
        self.skipped: dict[str, list[str]] = {}

    # ---------------------------------------------------------------- config

    def configs(self) -> dict[str, Mapping[str, Any]]:
        """Return the custom slot settings by subentry id."""
        return {
            subentry_id: subentry.data
            for subentry_id, subentry in self.manager.entry.subentries.items()
            if subentry.subentry_type == SUBENTRY_CUSTOM_SLOT
        }

    def wants(self, entry: er.RegistryEntry) -> bool:
        """Custom slots read the entities the user picked, not a platform."""
        return False

    def classify(
        self, entry: er.RegistryEntry, device: dr.DeviceEntry | None
    ) -> tuple[tuple[Any, ...], str] | None:
        """Not used: see collect()."""
        return None

    async def async_setup(self) -> None:
        """Tidy bindings left by edited or deleted slots, then follow the entities."""
        self._tidy_bindings()
        await super().async_setup()

    def _tidy_bindings(self) -> None:
        registry = self.manager.registry
        configs = self.configs()
        prefix = f"{self.key}:"
        for spool in list(registry.spools.values()):
            slot_id = spool.slot_id
            if not slot_id or not slot_id.startswith(prefix):
                continue
            subentry_id = slot_id.split(":")[1]
            data = configs.get(subentry_id)
            if data is None:
                LOGGER.debug("Custom slot %s was deleted; unbinding %s", slot_id, spool.id)
                registry.set_slot(spool.id, None)
                continue
            wanted = custom_slot_id(subentry_id, slot_kind(data))
            if slot_id != wanted:
                # The slot was edited from active to a material slot or back.
                binding = dict(spool.record.get("slot") or {})
                registry.set_slot(spool.id, binding | {"slot_id": wanted})
        known = set(configs)
        meters = self.state.get("meters", {})
        sources = self.state.get("sources", {})
        for subentry_id in [k for k in meters if k not in known]:
            meters.pop(subentry_id, None)
            sources.pop(subentry_id, None)

    @callback
    def async_shutdown(self) -> None:
        """Stop settle timers too."""
        for meter in self.meters.values():
            meter.async_shutdown()
        super().async_shutdown()

    def collect(self) -> dict[str, Tracked]:
        """Follow the entities each custom slot names, unless another adapter reads them."""
        ent_reg = er.async_get(self.hass)
        dev_reg = dr.async_get(self.hass)
        tracked: dict[str, Tracked] = {}
        skipped: dict[str, list[str]] = {}
        for subentry_id, data in self.configs().items():
            for role, conf in ROLE_KEYS.items():
                value = data.get(conf)
                if not value:
                    continue
                entity_id = er.async_resolve_entity_id(ent_reg, value)
                if entity_id is None:
                    continue
                entry = ent_reg.async_get(entity_id)
                if entry is not None:
                    if entry.disabled_by is not None:
                        continue
                    device = dev_reg.async_get(entry.device_id) if entry.device_id else None
                    if (other := self.claimed_elsewhere(entry, device)) is not None:
                        skipped.setdefault(subentry_id, []).append(f"{entity_id} ({other.name})")
                        continue
                tracked[f"{subentry_id}:{role}"] = Tracked(
                    registry_id=entry.id if entry is not None else entity_id,
                    entity_id=entity_id,
                    role=role,
                    group=(self.key, subentry_id),
                    device_id=entry.device_id if entry is not None else None,
                    config_entry_id=None,
                )
        for subentry_id, entities in skipped.items():
            if entities != self.skipped.get(subentry_id):
                LOGGER.warning(
                    "Custom slot %s: %s already read by another ReSpool adapter; left out",
                    self.configs()[subentry_id].get(CONF_NAME),
                    ", ".join(entities),
                )
        self.skipped = skipped
        return tracked

    # ------------------------------------------------------------------ slots

    def slots(self) -> list[Slot]:
        """Return one slot per custom slot."""
        out = []
        configs = self.configs()
        for subentry_id in sorted(configs, key=lambda k: str(configs[k].get(CONF_NAME))):
            data = configs[subentry_id]
            roles = self.roles((self.key, subentry_id))
            name = str(data.get(CONF_NAME) or "Custom slot")
            kind = slot_kind(data)
            note = NOTE_ACTIVE if kind == SLOT_KIND_ACTIVE else NOTE_SLOT
            if skipped := self.skipped.get(subentry_id):
                note += f" Left out, as another adapter reads them: {', '.join(skipped)}."
            material_state = self.get_state(roles.get("material"))
            material = state_value(material_state)
            if material is not None and material.strip().lower() in EMPTY_MATERIAL:
                material = None
            if kind == SLOT_KIND_ACTIVE:
                slot = self.active_slot(subentry_id, name, write_note=note)
                loaded: bool | None = None
            else:
                loaded = self._loaded(roles, material_state)
                device_id = next(
                    (roles[r].device_id for r in ("material", "loaded") if r in roles), None
                )
                slot = Slot(
                    slot_id=custom_slot_id(subentry_id, kind),
                    adapter=self.key,
                    printer=device_label(self.device(device_id)) or name,
                    unit=None,
                    label=name,
                    loaded=loaded,
                    can_write=False,
                    write_note=note,
                )
            if loaded is not False:
                slot.material = material
                slot.color_hex = self._color(self.get_state(roles.get("color")))
                pct, grams = self._remaining(data, self.get_state(roles.get("remaining")))
                slot.reported_remaining_pct = pct
                slot.reported_remaining_g = grams
            slot.context = {"subentry_id": subentry_id}
            out.append(slot)
        return out

    def _loaded(self, roles: dict[str, Tracked], material_state: State | None) -> bool | None:
        """Read the loaded entity, else whether the material entity names one."""
        if "loaded" in roles:
            return truth(state_value(self.get_state(roles["loaded"])))
        value = state_value(material_state)
        if value is None:
            return None
        return value.strip().lower() not in EMPTY_MATERIAL

    @staticmethod
    def _color(state: State | None) -> str | None:
        if state is None:
            return None
        return hex6(state_value(state)) or hex6(state.attributes.get("color_hex"))

    @staticmethod
    def _remaining(
        data: Mapping[str, Any], state: State | None
    ) -> tuple[float | None, float | None]:
        value = to_float(state_value(state))
        if value is None or state is None:
            return None, None
        if data.get(CONF_REMAINING_UNIT) == REMAINING_GRAMS:
            unit = state.attributes.get(ATTR_UNIT_OF_MEASUREMENT)
            return None, to_canonical(value, unit, "mass", "g")
        return value, None

    # ------------------------------------------------------------ consumption

    def usage_live(self, slot_id: str) -> bool:
        """Behind while the used or the printing entity has no value."""
        return self.reporting((self.key, slot_id.split(":")[1]), "used", "printing")

    def reel_leaves(self, slot_id: str, spool_id: str, late: bool) -> bool:
        """Charge the reel what the open print was seen to use."""
        if (meter := self.meters.get(slot_id.split(":")[1])) is not None:
            meter.release()
        return True

    def _meter(self, subentry_id: str, data: Mapping[str, Any]) -> UsageMeter:
        meter = self.meters.get(subentry_id)
        if meter is None:
            # A slot edited to read another figure starts afresh.
            source = "|".join(
                str(data.get(k)) for k in (CONF_USED_ENTITY, CONF_USED_MEASURE, CONF_USED_MODE)
            )
            sources = self.state.setdefault("sources", {})
            if sources.get(subentry_id) != source:
                self.state.setdefault("meters", {}).pop(subentry_id, None)
                sources[subentry_id] = source
                self.save_state()

            def charge(amount: float) -> None:
                self._charge(subentry_id, amount)

            meter = UsageMeter(
                self,
                subentry_id,
                per_print=data.get(CONF_USED_MODE) == MODE_PER_PRINT,
                charge=charge,
                slot_id=custom_slot_id(subentry_id, slot_kind(data)),
            )
            self.meters[subentry_id] = meter
        return meter

    def _charge(self, subentry_id: str, amount: float) -> None:
        data = self.configs().get(subentry_id)
        if data is None:
            return
        kind = slot_kind(data)
        slot_id = custom_slot_id(subentry_id, kind)
        source = SOURCE_PRINT if kind == SLOT_KIND_ACTIVE else self.key
        if data.get(CONF_USED_MEASURE) == MEASURE_LENGTH:
            self.manager.charge_slot_length(slot_id, amount, source)
        else:
            self.manager.charge_slot(slot_id, amount, source)

    @staticmethod
    def _reading(data: Mapping[str, Any], state: State | None) -> float | None:
        value = to_float(state_value(state))
        if value is None or state is None:
            return None
        length = data.get(CONF_USED_MEASURE) == MEASURE_LENGTH
        return to_canonical(
            value,
            state.attributes.get(ATTR_UNIT_OF_MEASUREMENT),
            MEASURE_LENGTH if length else "mass",
            "mm" if length else "g",
        )

    def on_discovered(self) -> None:
        """Catch up on what was used while ReSpool was not running."""
        configs = self.configs()
        for subentry_id, data in configs.items():
            roles = self.roles((self.key, subentry_id))
            if "used" not in roles:
                continue
            self._meter(subentry_id, data).resume(
                self._reading(data, self.get_state(roles["used"])),
                printing_value(state_value(self.get_state(roles.get("printing")))),
            )

    def on_state_change(
        self, tracked: Tracked, old_state: State | None, new_state: State | None
    ) -> None:
        """Charge increases of the used entity, grouped per print when printing is known."""
        subentry_id = tracked.group[1]
        data = self.configs().get(subentry_id)
        if data is None or "used" not in self.roles(tracked.group):
            return
        meter = self._meter(subentry_id, data)
        if tracked.role == "used":
            meter.reading(self._reading(data, new_state))
        elif tracked.role == "printing":
            meter.printing(printing_value(state_value(new_state)))

    def diagnostics(self) -> dict[str, Any]:
        """Return adapter details."""
        return super().diagnostics() | {
            "skipped": self.skipped,
            "meters": {key: meter.data for key, meter in self.meters.items()},
        }
