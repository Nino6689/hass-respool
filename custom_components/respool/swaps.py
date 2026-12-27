"""Usage that straddles a reel swap.

Usage belongs to the reel that was in the slot while it was used, but printers
report it afterwards. When a reel leaves a slot while the printer's figures are
behind (it is offline, or only just back), what the printer reports next for
that slot may be the old reel's, the new reel's or both. Nothing can split it,
so it is charged to neither: the manager reports it instead.
"""

from __future__ import annotations

from collections.abc import Iterable
import math
import time
from typing import TYPE_CHECKING

from homeassistant.core import callback

from .const import LOGGER
from .models import SpoolEntry

if TYPE_CHECKING:
    from .manager import RespoolManager

# A printer that comes back may show its old figures first and the outstanding
# usage a little later; its figures count as up to date after this long.
SWAP_GRACE_SECONDS = 120.0


class SwapWatch:
    """Knows which slots' figures are behind, and which reel left one meanwhile."""

    def __init__(self, manager: RespoolManager) -> None:
        """Initialise the watch."""
        self._manager = manager
        self._registry = manager.registry
        # When each slot's figures came back (monotonic): None while they are
        # behind, -inf when they were live from the first look.
        self._back_at: dict[str, float | None] = {}

    def _live(self, slot_id: str) -> bool:
        adapter = self._manager.adapters.get(slot_id.split(":", 1)[0])
        if adapter is None:
            return True
        try:
            return adapter.usage_live(slot_id)
        except Exception:  # noqa: BLE001 - one adapter must not stop the others
            LOGGER.exception("ReSpool %s adapter failed to say if %s is live", adapter.key, slot_id)
            return True

    @callback
    def follow(self, slot_ids: Iterable[str]) -> None:
        """Note which slots' figures are behind, and when they come back."""
        for slot_id in slot_ids:
            if not self._live(slot_id):
                self._back_at[slot_id] = None
            elif slot_id not in self._back_at:
                # A swap from before a restart may still have usage to come.
                pending = slot_id in self._registry.swaps
                self._back_at[slot_id] = time.monotonic() if pending else -math.inf
            elif self._back_at[slot_id] is None:
                self._back_at[slot_id] = time.monotonic()
        self.prune()

    @callback
    def prune(self) -> None:
        """Forget swaps whose outstanding usage has had its time to arrive."""
        for slot_id in [s for s in self._registry.swaps if s in self._back_at and not self.late(s)]:
            del self._registry.swaps[slot_id]
            self._registry.async_schedule_save()

    def late(self, slot_id: str) -> bool:
        """Return True when a slot may still report usage from before now.

        Also for a slot not looked at yet: ReSpool itself was not running.
        """
        back_at = self._back_at.get(slot_id)
        return back_at is None or time.monotonic() - back_at < SWAP_GRACE_SECONDS

    @callback
    def reel_leaves(self, entry: SpoolEntry, slot_id: str) -> None:
        """Tell the adapter a reel leaves; remember it if the slot's figures are behind."""
        self.follow([slot_id])
        late = self.late(slot_id)
        adapter = self._manager.adapters.get(slot_id.split(":", 1)[0])
        if adapter is None:
            return
        try:
            outstanding = adapter.reel_leaves(slot_id, entry.id, late)
        except Exception:  # noqa: BLE001 - the spool must still be free to go
            LOGGER.exception("ReSpool %s adapter failed on a reel leaving %s", adapter.key, slot_id)
            outstanding = True
        if not late or not outstanding:
            return
        # The first reel to leave is the one the outstanding usage may be from.
        self._registry.swaps.setdefault(slot_id, entry.id)
        self._registry.async_schedule_save()

    def left_reel(self, slot_id: str) -> str | None:
        """Return the reel that left when usage reported now can't be attributed.

        None means the usage belongs to the reel in the slot.
        """
        occupant = self._registry.spool_in_slot(slot_id)
        left = None
        if self.late(slot_id):
            left = self._registry.swaps.get(slot_id)
            if left is None and self._manager.reports_other_reel(slot_id):
                # Swapped while the printer was out of sight; the binding follows.
                return occupant.id if occupant is not None else None
        if left is None or (occupant is not None and occupant.id == left):
            return None
        return left
