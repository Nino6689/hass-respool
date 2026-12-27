"""Elegoo adapter (integration domain `elegoo_printer`, danielcherubini/elegoo-homeassistant).

Shapes relied on, read from danielcherubini/elegoo-homeassistant main at
88847ec315117877e1b205144574ec226df469de. Not verified on a printer.

* unique_id `{mainboard id}_{key}` (coordinator.py#L396-398); entities have
  English names and mostly no translation_key.
* `a{n}_grams` (n = 1-4, sensor.py / definitions.py#L1382-1398): grams per
  G-code tool from the file header, filled once the print ends. Attributes
  `task_id`, `print_result` (complete / stopped / error), `usage`
  (`whole_print`, `until_stop`, `planned`, or None while printing).
  The values are rewritten after restarts, so jobs are de-duplicated on
  `task_id`. A1-A4 follow tool order (T0-T3), not the Canvas tray.
* Canvas: `a{n}_attributes` (state = filament type, attribute `enabled`),
  `a{n}_color` (#RRGGBB), `active_tray_id` ("00"-"03"),
  `print_status` (translation_key print_status; idle, printing, complete...).
* `percent_complete` (definitions.py#L797): percent done, None outside a print
  (sdcp/models/status.py#L98-122).
"""

from __future__ import annotations

from collections.abc import Callable
import re
from typing import Any

from homeassistant.core import HomeAssistant, State, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_call_later

from ..const import ADAPTER_ELEGOO, LOGGER
from ..models import Slot, to_float
from .base import EntityAdapter, Tracked, device_label, state_value
from .common import hex6
from .shares import PrintShares

DOMAIN = "elegoo_printer"
SLOT_RE = re.compile(r"_a([1-4])_(grams|attributes|color)$")
CHARGED_USAGE = {"whole_print", "until_stop"}
IDLE_STATES = {None, "idle", "complete", "stopped", "error", "unrecognized"}
SETTLE_SECONDS = 3.0
KEEP_TASKS = 50


class ElegooAdapter(EntityAdapter):
    """Canvas trays and per-print grams from the Elegoo integration."""

    key = ADAPTER_ELEGOO
    name = "Elegoo"
    domain = DOMAIN

    def __init__(self, hass: HomeAssistant, manager: Any) -> None:
        """Initialise the adapter."""
        super().__init__(hass, manager)
        self._pending: dict[str, Callable[[], None]] = {}

    def classify(
        self, entry: er.RegistryEntry, device: dr.DeviceEntry | None
    ) -> tuple[tuple[Any, ...], str] | None:
        """Recognise per-slot grams, Canvas trays and the job sensors."""
        if entry.domain != "sensor" or entry.device_id is None:
            return None
        unique_id = str(entry.unique_id or "")
        group = ("printer", entry.device_id)
        if match := SLOT_RE.search(unique_id):
            return group, f"{match.group(2)}_{match.group(1)}"
        if unique_id.endswith("_active_tray_id"):
            return group, "active_tray"
        if unique_id.endswith("_percent_complete"):
            return group, "progress"
        if entry.translation_key == "print_status" or unique_id.endswith("_print_status"):
            return group, "status"
        return None

    @callback
    def async_shutdown(self) -> None:
        """Cancel pending charges."""
        for cancel in self._pending.values():
            cancel()
        self._pending.clear()
        super().async_shutdown()

    def slots(self) -> list[Slot]:
        """Return the Canvas trays, or one spool holder without a Canvas."""
        out = []
        for group in self.groups():
            roles = self.roles(group)
            device_id = group[1]
            printer = device_label(self.device(device_id))
            canvas = sorted(
                {
                    int(role.split("_")[1])
                    for role in roles
                    if role.startswith(("attributes_", "color_"))
                }
            )
            note = "Elegoo printers have no filament write action."
            if canvas:
                for number in canvas:
                    attr_state = self.get_state(roles.get(f"attributes_{number}"))
                    color_state = self.get_state(roles.get(f"color_{number}"))
                    material = state_value(attr_state)
                    enabled = attr_state.attributes.get("enabled") if attr_state else None
                    if material is None and state_value(color_state) is None:
                        loaded = None
                    elif isinstance(enabled, bool):
                        loaded = enabled
                    else:
                        loaded = material is not None
                    out.append(
                        Slot(
                            slot_id=f"{self.key}:{device_id}:canvas:0:{number - 1}",
                            adapter=self.key,
                            printer=printer,
                            unit="Canvas",
                            label=f"Canvas · Slot {number}",
                            loaded=loaded,
                            material=material if loaded else None,
                            color_hex=hex6(state_value(color_state)) if loaded else None,
                            can_write=False,
                            write_note=note,
                        )
                    )
            elif any(role.startswith("grams_") for role in roles):
                out.append(
                    Slot(
                        slot_id=f"{self.key}:{device_id}:spool:0:0",
                        adapter=self.key,
                        printer=printer,
                        unit=None,
                        label="Spool holder",
                        loaded=None,
                        can_write=False,
                        write_note=note,
                    )
                )
        return out

    # ------------------------------------------------------------ consumption

    def usage_live(self, slot_id: str) -> bool:
        """Behind while the print status is unavailable."""
        return self.reporting(("printer", slot_id.split(":")[1]), "status")

    def reel_leaves(self, slot_id: str, spool_id: str, late: bool) -> bool:
        """Note how far the print had got: all its grams arrive at once, at the end."""
        device_id = slot_id.split(":")[1]
        status = self.roles(("printer", device_id)).get("status")
        if late or (status is not None and state_value(self.get_state(status)) not in IDLE_STATES):
            PrintShares(self, device_id).leaves(slot_id, spool_id, late)
        return False

    def _reached(self, device_id: str, percent: float | None) -> None:
        """Follow the print's progress and the tray it feeds from."""
        roles = self.roles(("printer", device_id))
        tray = state_value(self.get_state(roles.get("active_tray")))
        feeding = (
            f"{self.key}:{device_id}:canvas:0:{int(tray)}" if tray and tray.isdigit() else None
        )
        PrintShares(self, device_id).reached(percent, feeding)

    def _job(self, device_id: str) -> dict[str, Any]:
        return self.state.setdefault("jobs", {}).setdefault(device_id, {"trays": [], "charged": []})

    def on_state_change(
        self, tracked: Tracked, old_state: State | None, new_state: State | None
    ) -> None:
        """Track trays fed during a job; charge once per finished task."""
        device_id = tracked.group[1]
        job = self._job(device_id)
        if tracked.role == "status":
            old = state_value(old_state)
            new = state_value(new_state)
            if old in IDLE_STATES and new not in IDLE_STATES:
                job["trays"] = []
                if old is not None:
                    # Seen to start: this print is all after any earlier swap.
                    PrintShares(self, device_id).start()
                self.save_state()
            return
        if tracked.role == "progress":
            self._reached(device_id, to_float(state_value(new_state)))
            return
        if tracked.role == "active_tray":
            value = state_value(new_state)
            if value is not None and value.isdigit():
                tray = int(value)
                if tray not in job["trays"]:
                    job["trays"].append(tray)
                    self.save_state()
            return
        if (
            tracked.role.startswith("grams_")
            and new_state is not None
            and new_state.attributes.get("usage") in CHARGED_USAGE
        ):
            if cancel := self._pending.pop(device_id, None):
                cancel()

            @callback
            def _settled(_now: Any) -> None:
                self._charge_task(device_id)

            self._pending[device_id] = async_call_later(self.hass, SETTLE_SECONDS, _settled)

    @callback
    def _charge_task(self, device_id: str) -> None:
        """Charge a finished task once all per-slot sensors have settled."""
        self._pending.pop(device_id, None)
        roles = self.roles(("printer", device_id))
        job = self._job(device_id)
        tools: dict[int, float] = {}
        task_ids = set()
        whole = False
        for role, tracked in roles.items():
            if not role.startswith("grams_"):
                continue
            state = self.get_state(tracked)
            grams = to_float(state_value(state))
            if state is None or grams is None or grams <= 0:
                continue
            if state.attributes.get("usage") not in CHARGED_USAGE:
                continue
            whole = state.attributes.get("usage") == "whole_print"
            task_ids.add(str(state.attributes.get("task_id") or ""))
            tools[int(role.split("_")[1]) - 1] = grams
        if not tools or len(task_ids) != 1 or "" in task_ids:
            return
        task_id = task_ids.pop()
        if task_id in job["charged"]:
            return
        job["charged"] = [*job["charged"], task_id][-KEEP_TASKS:]
        shares = PrintShares(self, device_id)
        if whole and "progress" in roles:
            self._reached(device_id, 100.0)
        self.save_state()

        def charge(slot_id: str, grams: float) -> None:
            self.manager.charge_shares(slot_id, grams, self.key, shares.split(slot_id))

        try:
            self._charge_tools(device_id, task_id, tools, job, charge)
        finally:
            # That print is settled; the next one may start out of sight.
            shares.start()

    def _charge_tools(
        self,
        device_id: str,
        task_id: str,
        tools: dict[int, float],
        job: dict[str, Any],
        charge: Callable[[str, float], None],
    ) -> None:
        """Charge a task's grams per tool to the slots they came from."""
        slots = [s for s in self.slots() if s.slot_id.startswith(f"{self.key}:{device_id}:")]
        if len(slots) == 1 and slots[0].slot_id.endswith(":spool:0:0"):
            charge(slots[0].slot_id, sum(tools.values()))
            return
        trays = set(job.get("trays") or [])
        if not trays:
            loaded = [s for s in slots if s.loaded]
            if len(tools) == 1 and len(loaded) == 1:
                charge(loaded[0].slot_id, next(iter(tools.values())))
                return
            LOGGER.info("Elegoo task %s: no tray was seen feeding; charged nothing", task_id)
            return
        if len(tools) == 1 and len(trays) == 1:
            mapping = {next(iter(tools)): next(iter(trays))}
        elif set(tools) == trays:
            mapping = {tool: tool for tool in tools}
        else:
            LOGGER.info(
                "Elegoo task %s: tools %s and trays %s don't line up; charged nothing",
                task_id,
                sorted(tools),
                sorted(trays),
            )
            return
        for tool, tray in mapping.items():
            charge(f"{self.key}:{device_id}:canvas:0:{tray}", tools[tool])
