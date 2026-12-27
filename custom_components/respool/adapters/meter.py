"""Turn a printer's "filament used" figure into charges (active spools, contract 4.1).

A figure is either per print (it starts again from zero with each print, like
Klipper's `print_stats.filament_used`) or cumulative (it only grows; a drop
means the counter or the reel was reset). A meter remembers the last reading
in the adapter's persisted state, so increases seen across a Home Assistant
restart are still charged, and never charges a decrease.

With a printing signal, increases are collected per print and charged once
the print has finished or stopped (after a short settle time, because the
final figure often arrives just after the state changes). Without one, each
increase is charged as it comes.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from homeassistant.core import CALLBACK_TYPE, callback
from homeassistant.helpers.event import async_call_later

from ..const import LOGGER

if TYPE_CHECKING:
    from .base import Adapter

# Seconds to wait after a print ends before charging it.
SETTLE_SECONDS = 5.0

# Canonical units: grams for mass, millimetres for length.
MASS_TO_G = {"g": 1.0, "kg": 1000.0, "mg": 0.001}
LENGTH_TO_MM = {"mm": 1.0, "cm": 10.0, "m": 1000.0, "km": 1_000_000.0, "in": 25.4, "ft": 304.8}


def to_canonical(value: float, unit: str | None, measure: str, default_unit: str) -> float | None:
    """Convert a reading to grams (mass) or millimetres (length); None for an unknown unit."""
    table = MASS_TO_G if measure == "mass" else LENGTH_TO_MM
    factor = table.get((unit or default_unit).strip().lower())
    return None if factor is None else value * factor


class UsageMeter:
    """Charges increases of one filament-used figure."""

    def __init__(
        self,
        adapter: Adapter,
        key: str,
        *,
        per_print: bool,
        charge: Callable[[float], None],
        slot_id: str | None = None,
    ) -> None:
        """Initialise; `charge` receives an amount in the figure's canonical unit."""
        self.adapter = adapter
        self.key = key
        self.per_print = per_print
        self._charge = charge
        self._slot_id = slot_id
        self._timer: CALLBACK_TYPE | None = None

    @property
    def data(self) -> dict[str, Any]:
        """Return the persisted state: last reading and the open print, if any."""
        return self.adapter.state.setdefault("meters", {}).setdefault(self.key, {})

    @property
    def job(self) -> dict[str, Any] | None:
        """Return the print being collected, if any."""
        return self.data.get("job")

    def reading(self, value: float | None) -> None:
        """Take a new reading of the figure (None while it is unavailable)."""
        if value is None or value < 0:
            return
        data = self.data
        last = data.get("last")
        data["last"] = value
        if last is None:
            # First reading ever: nothing to compare with.
            self.adapter.save_state()
            return
        if value >= last:
            delta = value - last
        elif self.per_print:
            # A new print started the figure again from zero.
            delta = value
        else:
            # A cumulative figure went back: its counter or the reel was reset.
            LOGGER.debug("%s went back from %s to %s; re-based", self.key, last, value)
            delta = 0.0
        job = data.get("job")
        # What straddles a swap must not end up in the next reel's share of the print.
        straddles = (
            delta > 0
            and self._slot_id is not None
            and self.adapter.manager.swaps.left_reel(self._slot_id) is not None
        )
        if delta > 0 and job is not None and not straddles:
            job["acc"] = job.get("acc", 0.0) + delta
        self.adapter.save_state()
        if delta > 0 and (job is None or straddles):
            self._charge(delta)

    @callback
    def release(self) -> None:
        """Charge what the open print has used so far: its reel is about to leave."""
        job = self.job
        if job is None or job.get("acc", 0.0) <= 0:
            return
        used, job["acc"] = job["acc"], 0.0
        self.adapter.save_state()
        self._charge(used)

    @callback
    def printing(self, active: bool | None) -> None:
        """Follow the printer's printing state (None when unknown)."""
        if active is None:
            return
        job = self.job
        if active:
            if job is not None and job.get("ending"):
                # A new print began before the last one settled.
                self.finish()
                job = None
            if job is None:
                self.data["job"] = {"acc": 0.0, "ending": False}
                self.adapter.save_state()
            return
        if job is None or job.get("ending"):
            return
        job["ending"] = True
        self.adapter.save_state()
        self._cancel_timer()
        self._timer = async_call_later(self.adapter.hass, SETTLE_SECONDS, self._settled)

    @callback
    def _settled(self, _now: Any) -> None:
        self._timer = None
        self.finish()

    def finish(self) -> None:
        """Charge the collected print now."""
        self._cancel_timer()
        job = self.data.pop("job", None)
        self.adapter.save_state()
        if job is not None and job.get("acc", 0.0) > 0:
            self._charge(job["acc"])

    def resume(self, value: float | None, active: bool | None) -> None:
        """Catch up after a restart or rediscovery: fold in the reading, close a stale print."""
        self.reading(value)
        job = self.job
        if job is not None and (job.get("ending") or active is False):
            self.finish()
            return
        self.printing(active)

    def _cancel_timer(self) -> None:
        if self._timer is not None:
            self._timer()
            self._timer = None

    @callback
    def async_shutdown(self) -> None:
        """Stop the settle timer; an ending print is charged at the next start."""
        self._cancel_timer()
