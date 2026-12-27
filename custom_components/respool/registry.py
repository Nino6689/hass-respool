"""The spool registry: storage, record operations and crossing events."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from datetime import datetime
from typing import Any
import uuid

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    EVENT_CONSUMED,
    EVENT_EMPTY,
    EVENT_RUNNING_LOW,
    OP_LOG_SIZE,
    SAVE_DELAY,
    STORAGE_KEY,
    STORAGE_MINOR_VERSION,
    STORAGE_VERSION,
)
from .models import (
    RecordError,
    SpoolEntry,
    apply_app_fields,
    apply_lww_fields,
    as_number,
    merge_aliases,
    normalise_id,
    normalise_uid,
    parse_time,
    respool_id_from_uid,
    utcnow_iso,
)

type RegistryListener = Callable[[str, str], None]
"""Called with (kind, spool_id); kind is "added", "updated" or "removed"."""

TODO_NEEDS_ACTION = "needs_action"

# printer_key entries reported by slot-contract slots (docs/SLOT_CONTRACT.md).
PRINTER_KEY_TAG_UID = "tag_uid"
PRINTER_KEY_SKU = "sku"
SKU_ALIASES = ("sku", "anycubic_sku")
TODO_COMPLETED = "completed"


class RespoolStore(Store[dict[str, Any]]):
    """Versioned store with a migration hook."""

    async def _async_migrate_func(
        self, old_major_version: int, old_minor_version: int, old_data: dict[str, Any]
    ) -> dict[str, Any]:
        """Migrate stored data to the current version.

        Version 1.1 is the first schema. Later versions add their steps here,
        each one taking the data a version forward.
        """
        if old_major_version > STORAGE_VERSION:
            raise NotImplementedError("Stored data is from a newer ReSpool; refusing to downgrade")
        return empty_data() | old_data


def empty_data() -> dict[str, Any]:
    """Return a fresh, empty store layout."""
    return {
        "spools": {},
        "ops": [],
        "todo": [],
        "manual_slots": {},
        "adapters": {},
        "spoolman": {},
        "swaps": {},
    }


class SpoolRegistry:
    """Owns spool records and everything persisted for the integration."""

    def __init__(self, hass: HomeAssistant, threshold_pct: float) -> None:
        """Initialise the registry."""
        self.hass = hass
        self.threshold_pct = float(threshold_pct)
        self._store = RespoolStore(
            hass, STORAGE_VERSION, STORAGE_KEY, minor_version=STORAGE_MINOR_VERSION
        )
        self.spools: dict[str, SpoolEntry] = {}
        self._ops: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self.todo: list[dict[str, Any]] = []
        self.manual_slots: dict[str, dict[str, Any]] = {}
        # Free-form persisted state per adapter (counters, job snapshots).
        self.adapter_state: dict[str, dict[str, Any]] = {}
        self.spoolman_state: dict[str, Any] = {}
        # Slots a reel left while the printer still had usage to report -> that
        # reel (swaps.py).
        self.swaps: dict[str, str] = {}
        # Called before a spool leaves a slot, while it is still bound there.
        self.on_leave: Callable[[SpoolEntry, str], None] | None = None
        self._listeners: list[RegistryListener] = []
        self._todo_listeners: list[Callable[[], None]] = []

    # ------------------------------------------------------------------ storage

    async def async_load(self) -> None:
        """Load from storage."""
        data = await self._store.async_load() or empty_data()
        self.spools = {
            spool_id: SpoolEntry.from_store(item) for spool_id, item in data["spools"].items()
        }
        self._ops = OrderedDict((op_id, result) for op_id, result in data.get("ops", []))
        self.todo = list(data.get("todo", []))
        self.manual_slots = dict(data.get("manual_slots", {}))
        self.adapter_state = dict(data.get("adapters", {}))
        self.spoolman_state = dict(data.get("spoolman", {}))
        self.swaps = dict(data.get("swaps", {}))
        # Bring crossing flags in line with the current threshold without
        # firing events for what happened while Home Assistant was down.
        for entry in self.spools.values():
            entry.low = entry.is_running_low(self.threshold_pct)
            entry.empty = entry.remaining_g <= 0

    def _data_to_save(self) -> dict[str, Any]:
        return {
            "spools": {spool_id: entry.to_store() for spool_id, entry in self.spools.items()},
            "ops": [[op_id, result] for op_id, result in self._ops.items()],
            "todo": self.todo,
            "manual_slots": self.manual_slots,
            "adapters": self.adapter_state,
            "spoolman": self.spoolman_state,
            "swaps": self.swaps,
        }

    @callback
    def async_schedule_save(self) -> None:
        """Save soon."""
        self._store.async_delay_save(self._data_to_save, SAVE_DELAY)

    async def async_save_now(self) -> None:
        """Save immediately (used on unload)."""
        await self._store.async_save(self._data_to_save())

    async def async_remove_store(self) -> None:
        """Delete the stored data (the config entry was removed)."""
        await self._store.async_remove()

    # ---------------------------------------------------------------- listeners

    @callback
    def async_add_listener(self, listener: RegistryListener) -> Callable[[], None]:
        """Listen for spool changes."""
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    @callback
    def async_add_todo_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Listen for changes to the to-do list."""
        self._todo_listeners.append(listener)
        return lambda: self._todo_listeners.remove(listener)

    @callback
    def _notify(self, kind: str, spool_id: str) -> None:
        for listener in list(self._listeners):
            listener(kind, spool_id)

    @callback
    def _notify_todo(self) -> None:
        for listener in list(self._todo_listeners):
            listener()

    # ---------------------------------------------------------------- reading

    def get(self, spool_id: str) -> SpoolEntry:
        """Return a spool or raise RecordError."""
        try:
            key = normalise_id(spool_id)
        except RecordError:
            raise RecordError(f"no spool with id {spool_id}") from None
        if key not in self.spools:
            raise RecordError(f"no spool with id {key}")
        return self.spools[key]

    def public(self, spool_id: str) -> dict[str, Any]:
        """Return the contract record for a spool."""
        return self.spools[spool_id].public(self.threshold_pct)

    def records(self, include_archived: bool = False) -> list[dict[str, Any]]:
        """Return contract records, newest first by creation."""
        entries = [e for e in self.spools.values() if include_archived or not e.archived]
        entries.sort(key=lambda e: e.record.get("created_at", ""), reverse=True)
        return [e.public(self.threshold_pct) for e in entries]

    def find_by_alias(self, key: str, value: str) -> SpoolEntry | None:
        """Return the spool carrying an alias value, if any (archived ones last)."""
        matches = [
            e for e in self.spools.values() if (e.record.get("aliases") or {}).get(key) == value
        ]
        if not matches:
            return None
        matches.sort(key=lambda e: e.archived)
        return matches[0]

    def find_by_printer_key(self, key: str, value: str) -> SpoolEntry | None:
        """Return the spool a slot's printer_key entry names, if any (archived ones last).

        Besides contract aliases, slots that follow the ReSpool slot contract
        (docs/SLOT_CONTRACT.md) report `tag_uid` (the tag's factory UID: matches
        a spool's tag_uids, or the ReSpool ID derived from it) and `sku` (matches
        the alias `sku`, or `anycubic_sku`, which the app writes into ACE tags).
        """
        if key == PRINTER_KEY_TAG_UID:
            uid = normalise_uid(value)
            try:
                derived = respool_id_from_uid(uid)
            except RecordError:
                derived = None
            matches = [
                e
                for e in self.spools.values()
                if e.id == derived
                or uid in {normalise_uid(u) for u in e.record.get("tag_uids") or []}
            ]
        elif key == PRINTER_KEY_SKU:
            matches = [
                e
                for e in self.spools.values()
                if any((e.record.get("aliases") or {}).get(k) == value for k in SKU_ALIASES)
            ]
        else:
            return self.find_by_alias(key, value)
        if not matches:
            return None
        matches.sort(key=lambda e: e.archived)
        return matches[0]

    @staticmethod
    def key_conflicts(entry: SpoolEntry, key: str, value: str) -> bool:
        """Return True when a spool says it is a different reel from the one reported."""
        aliases = entry.record.get("aliases") or {}
        if key == PRINTER_KEY_TAG_UID:
            uids = {normalise_uid(u) for u in entry.record.get("tag_uids") or []}
            return bool(uids) and normalise_uid(value) not in uids
        if key == PRINTER_KEY_SKU:
            known = {aliases[k] for k in SKU_ALIASES if aliases.get(k)}
            return bool(known) and value not in known
        return key in aliases and aliases[key] != value

    def spool_in_slot(self, slot_id: str) -> SpoolEntry | None:
        """Return the spool bound to a slot."""
        for entry in self.spools.values():
            if entry.slot_id == slot_id:
                return entry
        return None

    # --------------------------------------------------------------- op log

    def op_result(self, op_id: str) -> dict[str, Any] | None:
        """Return the stored result for an op id, if it has been applied."""
        return self._ops.get(op_id)

    def remember_op(self, op_id: str, result: dict[str, Any]) -> None:
        """Remember an op result; keeps the newest OP_LOG_SIZE ids."""
        self._ops[op_id] = result
        self._ops.move_to_end(op_id)
        while len(self._ops) > OP_LOG_SIZE:
            self._ops.popitem(last=False)
        self.async_schedule_save()

    @property
    def op_count(self) -> int:
        """Return how many op ids are remembered."""
        return len(self._ops)

    # ---------------------------------------------------------- record changes

    def upsert(self, partial: dict[str, Any]) -> tuple[SpoolEntry, bool]:
        """Create or update a spool's app-owned fields. Returns (entry, created)."""
        if not isinstance(partial, dict):
            raise RecordError("spool must be an object")
        spool_id = normalise_id(partial.get("id"))
        now = dt_util.utcnow()
        created = spool_id not in self.spools
        if created:
            entry = SpoolEntry(
                record={
                    "id": spool_id,
                    "aliases": {},
                    "tag_uids": [],
                    "slot": None,
                    "archived_at": None,
                    "created_at": now.isoformat(),
                    "updated_at": now.isoformat(),
                }
            )
        else:
            entry = self.spools[spool_id]
        # Validate into a copy so a bad field leaves the record untouched.
        record = dict(entry.record)
        apply_app_fields(record, partial)
        incoming_at = (
            parse_time(partial["updated_at"], "updated_at") if partial.get("updated_at") else now
        )
        apply_lww_fields(record, partial, incoming_at)
        if "archived_at" in partial:
            archived = partial["archived_at"]
            record["archived_at"] = (
                parse_time(archived, "archived_at").isoformat() if archived else None
            )
        entry.record = record
        if partial.get("measured_g") is not None and partial.get("measured_at"):
            self._apply_measurement(entry, partial["measured_g"], partial["measured_at"])
        entry.record["updated_at"] = now.isoformat()
        if created:
            self.spools[spool_id] = entry
        self._after_change(entry, "added" if created else "updated")
        return entry, created

    def measure(self, spool_id: str, measured_g: Any, measured_at: Any) -> tuple[SpoolEntry, bool]:
        """Record a scale reading. Returns (entry, applied); older readings are ignored."""
        entry = self.get(spool_id)
        applied = self._apply_measurement(entry, measured_g, measured_at)
        if applied:
            entry.record["updated_at"] = utcnow_iso()
            self._after_change(entry, "updated")
        return entry, applied

    def _apply_measurement(self, entry: SpoolEntry, measured_g: Any, measured_at: Any) -> bool:
        grams = as_number(measured_g, "measured_g", minimum=0)
        if grams is None:
            raise RecordError("measured_g is required")
        now = dt_util.utcnow()
        at = parse_time(measured_at, "measured_at") if measured_at else now
        # A phone clock running ahead would hide the next usage; clamp to now.
        at = min(at, now)
        if (
            entry.measured
            and entry.record.get("measured_at")
            and parse_time(entry.record["measured_at"]) >= at
        ):
            return False
        entry.record["measured_g"] = grams
        entry.record["measured_at"] = at.isoformat()
        entry.measured = True
        entry.prune_usage()
        return True

    def consume(
        self,
        spool_id: str,
        grams: Any,
        source: str,
        slot_id: str | None = None,
        at: datetime | None = None,
    ) -> SpoolEntry:
        """Charge usage to a spool and fire respool_consumed."""
        entry = self.get(spool_id)
        amount = as_number(grams, "grams")
        if amount is None or amount <= 0:
            raise RecordError("grams must be more than 0")
        when = at or dt_util.utcnow()
        entry.add_usage(amount, source, slot_id, when)
        entry.record["updated_at"] = utcnow_iso()
        self.hass.bus.async_fire(
            EVENT_CONSUMED,
            {"id": entry.id, "grams": round(amount, 2), "source": source, "slot_id": slot_id},
        )
        self._after_change(entry, "updated")
        return entry

    def _leave_slot(self, entry: SpoolEntry, new_slot_id: str | None = None) -> None:
        """Announce that a spool is about to leave its slot, if it does."""
        if self.on_leave is not None and entry.slot_id and entry.slot_id != new_slot_id:
            self.on_leave(entry, entry.slot_id)

    def set_slot(self, spool_id: str, slot: dict[str, Any] | None) -> SpoolEntry:
        """Bind or unbind a spool. Pass the full slot object or None."""
        entry = self.get(spool_id)
        self._leave_slot(entry, slot["slot_id"] if slot else None)
        entry.record["slot"] = slot
        entry.record["updated_at"] = utcnow_iso()
        self._after_change(entry, "updated")
        return entry

    def archive(self, spool_id: str, archived_at: Any) -> SpoolEntry:
        """Archive (used up) or restore (archived_at None) a spool."""
        entry = self.get(spool_id)
        if archived_at:
            self._leave_slot(entry)
        entry.record["archived_at"] = (
            parse_time(archived_at, "archived_at").isoformat() if archived_at else None
        )
        if archived_at:
            entry.record["slot"] = None
        entry.record["updated_at"] = utcnow_iso()
        self._after_change(entry, "updated")
        return entry

    def set_alias(self, spool_id: str, key: str, value: str | None) -> SpoolEntry:
        """Set or clear one alias (integration-owned aliases such as spoolman_id)."""
        entry = self.get(spool_id)
        merge_aliases(entry.record, {key: value})
        entry.record["updated_at"] = utcnow_iso()
        self._after_change(entry, "updated")
        return entry

    def delete(self, spool_id: str) -> str:
        """Remove a spool record."""
        entry = self.get(spool_id)
        self._leave_slot(entry)
        del self.spools[entry.id]
        self._remove_todo_for(entry.id)
        self.async_schedule_save()
        self._notify("removed", entry.id)
        return entry.id

    @callback
    def async_set_threshold(self, threshold_pct: float) -> None:
        """Change the running-low threshold and re-evaluate every spool."""
        self.threshold_pct = float(threshold_pct)
        for entry in list(self.spools.values()):
            self._after_change(entry, "updated")

    # ------------------------------------------------------------- crossings

    def _after_change(self, entry: SpoolEntry, kind: str) -> None:
        low = entry.is_running_low(self.threshold_pct)
        if low and not entry.low:
            entry.low = True
            self.hass.bus.async_fire(
                EVENT_RUNNING_LOW,
                {
                    "id": entry.id,
                    "name": entry.display_name,
                    "remaining_g": round(entry.remaining_g, 1),
                    "remaining_pct": round(entry.remaining_pct, 1),
                },
            )
            self._add_todo_for(entry)
        elif not low and entry.low:
            # Restocked, re-weighed above the threshold or archived.
            entry.low = False
            self._remove_todo_for(entry.id)
        elif low:
            self._refresh_todo_for(entry)

        empty = not entry.archived and entry.remaining_g <= 0
        if empty and not entry.empty:
            entry.empty = True
            self.hass.bus.async_fire(EVENT_EMPTY, {"id": entry.id, "name": entry.display_name})
        elif not empty and entry.empty:
            entry.empty = False

        self.async_schedule_save()
        self._notify(kind, entry.id)

    # ----------------------------------------------------------------- to-do

    def _todo_text(self, entry: SpoolEntry) -> tuple[str, str]:
        summary = entry.display_name
        details = [
            str(part)
            for part in (
                entry.record.get("brand"),
                entry.record.get("material"),
                entry.record.get("subtype"),
                entry.record.get("color_hex"),
            )
            if part
        ]
        description = f"{entry.remaining_g:.0f} g left ({entry.remaining_pct:.0f}%)"
        if details:
            description = f"{' '.join(details)}. {description}"
        return summary, description

    def _add_todo_for(self, entry: SpoolEntry) -> None:
        if any(item.get("spool_id") == entry.id for item in self.todo):
            self._refresh_todo_for(entry)
            return
        summary, description = self._todo_text(entry)
        self.todo.append(
            {
                "uid": uuid.uuid4().hex,
                "summary": summary,
                "description": description,
                "status": TODO_NEEDS_ACTION,
                "due": None,
                "spool_id": entry.id,
            }
        )
        self.async_schedule_save()
        self._notify_todo()

    def _refresh_todo_for(self, entry: SpoolEntry) -> None:
        for item in self.todo:
            if item.get("spool_id") == entry.id and item.get("auto_text", True):
                summary, description = self._todo_text(entry)
                if (item["summary"], item.get("description")) != (summary, description):
                    item["summary"] = summary
                    item["description"] = description
                    self.async_schedule_save()
                    self._notify_todo()

    def _remove_todo_for(self, spool_id: str) -> None:
        before = len(self.todo)
        self.todo = [item for item in self.todo if item.get("spool_id") != spool_id]
        if len(self.todo) != before:
            self.async_schedule_save()
            self._notify_todo()

    @callback
    def async_todo_create(self, item: dict[str, Any]) -> None:
        """Add a user item."""
        self.todo.append({"uid": uuid.uuid4().hex, "spool_id": None} | item)
        self.async_schedule_save()
        self._notify_todo()

    @callback
    def async_todo_update(self, uid: str, changes: dict[str, Any]) -> None:
        """Update an item. Editing the text of a ReSpool item stops automatic text updates."""
        for item in self.todo:
            if item["uid"] == uid:
                if item.get("spool_id") and (
                    changes.get("summary", item["summary"]) != item["summary"]
                    or changes.get("description", item.get("description"))
                    != item.get("description")
                ):
                    item["auto_text"] = False
                item.update(changes)
                self.async_schedule_save()
                self._notify_todo()
                return
        raise RecordError(f"no to-do item {uid}")

    @callback
    def async_todo_delete(self, uids: list[str]) -> None:
        """Delete items."""
        self.todo = [item for item in self.todo if item["uid"] not in set(uids)]
        self.async_schedule_save()
        self._notify_todo()

    @callback
    def async_todo_move(self, uid: str, previous_uid: str | None) -> None:
        """Move an item after another (or to the top)."""
        item = next((i for i in self.todo if i["uid"] == uid), None)
        if item is None:
            raise RecordError(f"no to-do item {uid}")
        self.todo.remove(item)
        if previous_uid is None:
            self.todo.insert(0, item)
        else:
            index = next((n for n, i in enumerate(self.todo) if i["uid"] == previous_uid), None)
            if index is None:
                self.todo.insert(0, item)
                raise RecordError(f"no to-do item {previous_uid}")
            self.todo.insert(index + 1, item)
        self.async_schedule_save()
        self._notify_todo()

    # ------------------------------------------------------------- manual slots

    def add_manual_slot(self, name: str, printer: str | None) -> str:
        """Create a named manual slot; returns its key."""
        if not name or not isinstance(name, str):
            raise RecordError("name is required")
        key = uuid.uuid4().hex[:12]
        self.manual_slots[key] = {"name": name, "printer": printer or None}
        self.async_schedule_save()
        return key

    def remove_manual_slot(self, key: str) -> None:
        """Remove a manual slot."""
        if key not in self.manual_slots:
            raise RecordError(f"no manual slot {key}")
        del self.manual_slots[key]
        self.async_schedule_save()
