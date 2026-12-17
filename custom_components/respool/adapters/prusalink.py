"""PrusaLink adapter (core integration `prusalink`).

Read from home-assistant/core dev at 3d2f299b7b6c2188e3a7d354378d8fda4ceab6d2:
unique_id is `{entry_id}_{key}` and the only filament entity is
`printer.telemetry.material` (translation_key `material`), the material name
of the selected tool (homeassistant/components/prusalink/sensor.py#L59-242).
Core exposes no filament grams, per print or per tool, and no write action.

So this adapter gives each PrusaLink printer one slot that shows the loaded
material. ReSpool can bind a spool to it, but usage has to come from a scale
reading or the `respool.consume` action.
"""

from __future__ import annotations

from typing import Any

from homeassistant.helpers import device_registry as dr, entity_registry as er

from ..const import ADAPTER_PRUSALINK
from ..models import Slot
from .base import EntityAdapter, device_label, state_value

DOMAIN = "prusalink"
NO_MATERIAL = {"---", "", "none", "None"}


class PrusaLinkAdapter(EntityAdapter):
    """The loaded material on PrusaLink printers."""

    key = ADAPTER_PRUSALINK
    name = "PrusaLink"
    domain = DOMAIN

    def classify(
        self, entry: er.RegistryEntry, device: dr.DeviceEntry | None
    ) -> tuple[tuple[Any, ...], str] | None:
        """Recognise the material sensor."""
        if entry.domain != "sensor" or entry.device_id is None:
            return None
        if entry.translation_key == "material" or str(entry.unique_id).endswith(
            "_printer.telemetry.material"
        ):
            return ("printer", entry.device_id), "material"
        return None

    def slots(self) -> list[Slot]:
        """Return one slot per printer."""
        out = []
        for group in self.groups():
            device_id = group[1]
            value = state_value(self.get_state(self.roles(group).get("material")))
            loaded = None if value is None else value not in NO_MATERIAL
            out.append(
                Slot(
                    slot_id=f"{self.key}:{device_id}:tool:0:0",
                    adapter=self.key,
                    printer=device_label(self.device(device_id)),
                    unit=None,
                    label="Tool 1",
                    loaded=loaded,
                    material=value if loaded else None,
                    can_write=False,
                    write_note=(
                        "PrusaLink reports no filament use and has no filament action. "
                        "Weigh the spool in the app or use the consume action."
                    ),
                )
            )
        return out
