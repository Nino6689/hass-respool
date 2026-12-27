"""Split a print between the reels a slot held (printers that report grams at the end).

Such a printer gives one figure per slot when the print is over. This follows
how far each slot had fed, in whatever the printer counts up during a print
(extruded length, percent done), and notes that when a reel leaves. The figure
is then divided in the same proportion.

Where a reel left out of sight, what was fed until the printer was back and up
to date belongs to nobody in particular.
"""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any, NamedTuple

from homeassistant.core import callback
from homeassistant.util import dt as dt_util

if TYPE_CHECKING:
    from .base import Adapter

# Fed while the printer did not say from which slot: counts for all of them.
ANY_SLOT = "*"
# A position this far below the last one is another print's. Less is a
# correction: a Kobra S1 took a finished print from 1373 mm back to 1322.
SAME_PRINT = 0.9


class Share(NamedTuple):
    """One reel's part of what a slot used during a print."""

    part: float
    # The reel that had the slot then; None for the one that has it now.
    reel: str | None = None
    # Nobody can tell whose this is; the reel that left the slot.
    left: str | None = None
    # When the reel left, which is when its use ended.
    at: datetime | None = None


class PrintShares:
    """Which reel a printer's slots held during the open print, kept across restarts."""

    def __init__(self, adapter: Adapter, key: str) -> None:
        """Initialise for one printer of an adapter."""
        self.adapter = adapter
        self.key = key

    @property
    def data(self) -> dict[str, Any]:
        """Return the persisted state: position, fed per slot, reels that left."""
        return self.adapter.state.setdefault("shares", {}).setdefault(self.key, {})

    @callback
    def start(self) -> None:
        """Forget the last print."""
        for key in ("at", "fed", "reels", "empty"):
            self.data.pop(key, None)
        self.adapter.save_state()

    @callback
    def reached(self, position: float | None, feeding: str | None = None) -> None:
        """Follow the print's position; what it gained came from `feeding`, if known."""
        if position is None:
            return
        if position < self.data.get("at", 0.0) * SAME_PRINT:
            # Whoever left out of sight may still have fed the new print.
            unseen = {
                slot: marks[-1:]
                for slot, marks in self.data.get("reels", {}).items()
                if marks[-1]["to"] is None
            }
            self.start()
            self.data["reels"] = unseen
        gained = position - self.data.get("at", 0.0)
        if gained > 0:
            self.data["at"] = position
        self.fed(gained, feeding)

    @callback
    def fed(self, amount: float, slot_id: str | None) -> None:
        """Count what a slot fed. Saved with the next swap or save, not each time."""
        if amount > 0:
            fed = self.data.setdefault("fed", {})
            fed[slot_id or ANY_SLOT] = fed.get(slot_id or ANY_SLOT, 0.0) + amount
        for slot, marks in self.data.get("reels", {}).items():
            if marks[-1]["to"] is None and not self.adapter.manager.swaps.late(slot):
                # Back in sight: from here on it is the reel in the slot.
                marks[-1]["to"] = self._used(slot)
                self.adapter.save_state()

    def _used(self, slot_id: str) -> float:
        fed = self.data.get("fed", {})
        return fed.get(ANY_SLOT, 0.0) + fed.get(slot_id, 0.0)

    @callback
    def emptied(self, slot_id: str) -> None:
        """Note that a slot was seen empty: its reel left now, whenever that is recorded."""
        self.data.setdefault("empty", {})[slot_id] = [
            self._used(slot_id),
            dt_util.utcnow().isoformat(),
        ]
        self.adapter.save_state()

    @callback
    def leaves(self, slot_id: str, spool_id: str, late: bool) -> None:
        """Note a reel that leaves during the print; `late`: while the figures are behind."""
        marks = self.data.setdefault("reels", {}).setdefault(slot_id, [])
        if marks and marks[-1]["to"] is None:
            if late:
                # Still out of sight since the first reel left.
                return
            marks[-1]["to"] = self._used(slot_id)
        to, on = self.data.get("empty", {}).pop(slot_id, None) or (
            self._used(slot_id),
            dt_util.utcnow().isoformat(),
        )
        marks.append({"id": spool_id, "to": to, "on": on})
        if late:
            marks.append({"left": spool_id, "to": None})
        self.adapter.save_state()

    def noted(self, slot_id: str) -> bool:
        """Return True when a reel left this slot during the print."""
        return bool(self.data.get("reels", {}).get(slot_id))

    @callback
    def split(self, slot_id: str) -> list[Share]:
        """Return the shares of what the slot used, and forget them: it is being charged."""
        marks = self.data.get("reels", {}).pop(slot_id, None)
        self.adapter.save_state()
        if not marks:
            return [Share(1.0)]
        total = self._used(slot_id)
        if total <= 0:
            # Never seen feeding: no way to tell the reels' use apart.
            return [Share(1.0, left=marks[0]["id"])]
        occupant = self.adapter.manager.registry.spool_in_slot(slot_id)
        owners = [mark.get("id") for mark in marks] + [occupant.id if occupant else None]
        shares = []
        start = 0.0
        for index, mark in enumerate(marks):
            end = total if mark["to"] is None else min(max(mark["to"], start), total)
            part, start = (end - start) / total, end
            if part <= 0:
                continue
            if "id" in mark:
                shares.append(Share(part, reel=mark["id"], at=dt_util.parse_datetime(mark["on"])))
            elif owners[index + 1] == mark["left"]:
                # The same reel was back in: it was its own all along.
                shares.append(Share(part, reel=mark["left"]))
            else:
                shares.append(Share(part, left=mark["left"]))
        if start < total:
            shares.append(Share((total - start) / total))
        return shares
