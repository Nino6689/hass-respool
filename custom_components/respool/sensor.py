"""Sensors: remaining, percent, slot and location per spool; totals."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, UnitOfMass
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .entity import SpoolEntity, TotalsEntity
from .manager import RespoolManager
from .models import SpoolEntry

if TYPE_CHECKING:
    from . import RespoolConfigEntry

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class SpoolSensorDescription(SensorEntityDescription):
    """Describes a spool sensor."""

    value_fn: Callable[[SpoolEntry], Any]
    attrs_fn: Callable[[SpoolEntry], Mapping[str, Any]] | None = None


@dataclass(frozen=True, kw_only=True)
class TotalsSensorDescription(SensorEntityDescription):
    """Describes a totals sensor."""

    value_fn: Callable[[RespoolManager], Any]


def _details(spool: SpoolEntry) -> dict[str, Any]:
    record = spool.record
    return {
        "spool_id": spool.id,
        "brand": record.get("brand"),
        "material": record.get("material"),
        "color_hex": record.get("color_hex"),
        "colors_hex": record.get("colors_hex") or [],
        "full_g": spool.full_g,
        "measured_g": round(spool.measured_g, 1),
        "measured_at": spool.measured_at.isoformat(),
        "consumed_g": round(spool.consumed_g, 1),
        "archived": spool.archived,
    }


def _slot_attrs(spool: SpoolEntry) -> dict[str, Any]:
    slot = spool.record.get("slot") or {}
    return {
        "slot_id": slot.get("slot_id"),
        "printer": slot.get("printer"),
        "source": slot.get("source"),
        "bound_at": slot.get("bound_at"),
    }


def _slot_value(spool: SpoolEntry) -> str | None:
    slot = spool.record.get("slot")
    if not slot:
        return None
    parts = [slot.get("printer"), slot.get("label")]
    return " · ".join(str(p) for p in parts if p) or slot.get("slot_id")


SPOOL_SENSORS: tuple[SpoolSensorDescription, ...] = (
    SpoolSensorDescription(
        key="remaining",
        translation_key="remaining",
        device_class=SensorDeviceClass.WEIGHT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfMass.GRAMS,
        suggested_display_precision=0,
        value_fn=lambda spool: round(spool.remaining_g, 1),
        attrs_fn=_details,
    ),
    SpoolSensorDescription(
        key="remaining_percent",
        translation_key="remaining_percent",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=0,
        value_fn=lambda spool: round(spool.remaining_pct, 1),
    ),
    SpoolSensorDescription(
        key="slot",
        translation_key="slot",
        value_fn=_slot_value,
        attrs_fn=_slot_attrs,
    ),
    SpoolSensorDescription(
        key="location",
        translation_key="location",
        value_fn=lambda spool: spool.record.get("location") or None,
    ),
)


def _active(manager: RespoolManager) -> list[SpoolEntry]:
    return [spool for spool in manager.registry.spools.values() if not spool.archived]


TOTALS_SENSORS: tuple[TotalsSensorDescription, ...] = (
    TotalsSensorDescription(
        key="spool_count",
        translation_key="spool_count",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda manager: len(_active(manager)),
    ),
    TotalsSensorDescription(
        key="running_low_count",
        translation_key="running_low_count",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda manager: sum(
            1 for s in _active(manager) if s.is_running_low(manager.registry.threshold_pct)
        ),
    ),
    TotalsSensorDescription(
        key="total_remaining",
        translation_key="total_remaining",
        device_class=SensorDeviceClass.WEIGHT,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfMass.GRAMS,
        suggested_display_precision=0,
        value_fn=lambda manager: round(sum(s.remaining_g for s in _active(manager)), 1),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: RespoolConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up sensors, adding spool devices as spools appear."""
    manager = entry.runtime_data
    known: set[str] = set()

    @callback
    def add(spool_ids: list[str]) -> None:
        new = [s for s in spool_ids if s not in known and s in manager.registry.spools]
        known.update(new)
        async_add_entities(
            SpoolSensor(manager, spool_id, description)
            for spool_id in new
            for description in SPOOL_SENSORS
        )

    @callback
    def changed(kind: str, spool_id: str) -> None:
        if kind == "added":
            add([spool_id])
        elif kind == "removed":
            known.discard(spool_id)

    async_add_entities(TotalsSensor(manager, description) for description in TOTALS_SENSORS)
    add(list(manager.registry.spools))
    entry.async_on_unload(manager.registry.async_add_listener(changed))


class SpoolSensor(SpoolEntity, SensorEntity):
    """A sensor of one spool."""

    entity_description: SpoolSensorDescription
    _unrecorded_attributes = frozenset(
        {"spool_id", "brand", "material", "color_hex", "full_g", "measured_at", "bound_at"}
    )

    def __init__(
        self, manager: RespoolManager, spool_id: str, description: SpoolSensorDescription
    ) -> None:
        """Initialise the sensor."""
        super().__init__(manager, spool_id, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        """Return the value."""
        spool = self.spool
        return self.entity_description.value_fn(spool) if spool else None

    @property
    def extra_state_attributes(self) -> Mapping[str, Any] | None:
        """Return extra attributes."""
        spool = self.spool
        if spool is None or self.entity_description.attrs_fn is None:
            return None
        return self.entity_description.attrs_fn(spool)


class TotalsSensor(TotalsEntity, SensorEntity):
    """A totals sensor."""

    entity_description: TotalsSensorDescription

    def __init__(self, manager: RespoolManager, description: TotalsSensorDescription) -> None:
        """Initialise the sensor."""
        super().__init__(manager, description.key)
        self.entity_description = description

    @property
    def native_value(self) -> Any:
        """Return the value."""
        return self.entity_description.value_fn(self._manager)
