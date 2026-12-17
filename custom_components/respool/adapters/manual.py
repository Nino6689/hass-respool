"""Manual slots: named places for printers Home Assistant can't see."""

from __future__ import annotations

from ..const import ADAPTER_MANUAL, SUPPORT_MANUAL
from ..models import Slot
from .base import Adapter

NOTE = (
    "A manual slot. ReSpool can't see this printer, so record usage with a scale "
    "reading or the consume action."
)


def manual_slot_id(key: str) -> str:
    """Return the slot id of a manual slot."""
    return f"{ADAPTER_MANUAL}:{key}:manual:0:0"


class ManualAdapter(Adapter):
    """Slots the user creates with respool.add_manual_slot."""

    key = ADAPTER_MANUAL
    support = SUPPORT_MANUAL
    name = "Manual"
    domain = None

    def slots(self) -> list[Slot]:
        """Return the user's manual slots."""
        registry = self.manager.registry
        out = []
        for key, data in sorted(registry.manual_slots.items(), key=lambda kv: kv[1]["name"]):
            slot_id = manual_slot_id(key)
            out.append(
                Slot(
                    slot_id=slot_id,
                    adapter=self.key,
                    printer=data.get("printer"),
                    unit=None,
                    label=data["name"],
                    loaded=registry.spool_in_slot(slot_id) is not None,
                    can_write=False,
                    write_note=NOTE,
                )
            )
        return out
