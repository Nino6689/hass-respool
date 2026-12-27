"""The ReSpool manager: registry + adapters + ops + live subscriptions."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
import json
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.loader import async_get_integration
from homeassistant.util import dt as dt_util

from .adapters import ADAPTER_CLASSES, Adapter, EntityAdapter, WriteError
from .adapters.common import mm_to_grams
from .adapters.shares import Share
from .const import (
    ADAPTER_MANUAL,
    CONF_ADAPTER_PREFIX,
    CONF_ALLOW_WRITES,
    CONF_LOW_THRESHOLD,
    CONF_SPOOLMAN_URL,
    CONTRACT_VERSION,
    DEFAULT_LOW_THRESHOLD,
    DOMAIN,
    EVENT_UNASSIGNED,
    ISSUE_USAGE_UNASSIGNED,
    ISSUE_WRITE_REFUSED,
    LOGGER,
    spoolman_reads_usage,
)
from .models import RecordError, Slot, SpoolEntry, normalise_id, parse_time
from .registry import SpoolRegistry
from .spoolman import SpoolmanMirror, url_host, url_without_credentials
from .swaps import SwapWatch
from .websocket import subscribers

WRITE_TIMEOUT = 30
OP_TYPES = ("upsert", "measure", "assign", "unassign", "consume", "archive", "delete")


def totals_identifier(entry_id: str) -> tuple[str, str]:
    """Return the device identifier of the totals device."""
    return (DOMAIN, f"{entry_id}_totals")


# What a field report snapshot keeps (docs/FIELD_REPORTS.md): the domains
# adapters read, without the attributes that can carry a credential.
SNAPSHOT_DOMAINS = frozenset({"sensor", "binary_sensor", "number", "select", "text", "switch"})
SNAPSHOT_DROP = frozenset({"entity_picture", "access_token"})


class RespoolManager:
    """Runs one ReSpool config entry."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialise the manager."""
        self.hass = hass
        self.entry = entry
        options = {**entry.data, **entry.options}
        self.registry = SpoolRegistry(
            hass, float(options.get(CONF_LOW_THRESHOLD, DEFAULT_LOW_THRESHOLD))
        )
        self.allow_writes: bool = bool(options.get(CONF_ALLOW_WRITES, True))
        self.spoolman_url: str | None = options.get(CONF_SPOOLMAN_URL) or None
        # Off: ReSpool counts usage itself and Spoolman only gets a copy.
        self.spoolman_reads_usage = spoolman_reads_usage(options)
        self.enabled_adapters = [
            cls.key
            for cls in ADAPTER_CLASSES
            if options.get(f"{CONF_ADAPTER_PREFIX}{cls.key}", True)
        ]
        self.adapters: dict[str, Adapter] = {}
        self.swaps = SwapWatch(self)
        # Grams reported but charged to no reel, by the reel that left (repair notice).
        self._unassigned: dict[str, float] = {}
        self.spoolman: SpoolmanMirror | None = None
        self.version = "0.0.0"
        self._last_slots: str | None = None
        self._refresh_pending = False
        self._unsubs: list[Callable[[], None]] = []
        self._bound_tasks: set[asyncio.Task[None]] = set()
        # Whether each slot last reported a reel, to tell "emptied" apart from
        # "still empty": a reel the user put in an empty slot stays bound
        # until it has been loaded and taken out again.
        self._was_loaded: dict[str, bool] = {}
        # Spools whose device Home Assistant is removing itself (device page delete).
        self.devices_removed_by_ha: set[str] = set()

    # ---------------------------------------------------------------- lifecycle

    async def async_setup(self) -> None:
        """Load the registry and start the adapters."""
        integration = await async_get_integration(self.hass, DOMAIN)
        self.version = str(integration.version or "0.0.0")
        await self.registry.async_load()
        self._unsubs.append(self.registry.async_add_listener(self._spool_changed))
        self.registry.on_leave = self.swaps.reel_leaves
        for cls in ADAPTER_CLASSES:
            if cls.key in self.enabled_adapters:
                adapter = cls(self.hass, self)
                self.adapters[cls.key] = adapter
                await adapter.async_setup()
        self._remove_stale_devices()
        self._refresh()
        # Apps subscribed before a reload get a fresh snapshot.
        self._send(self.snapshot())
        if self.spoolman_url:
            self.spoolman = SpoolmanMirror(self.hass, self, self.spoolman_url)
            self.spoolman.async_start()

    async def async_unload(self) -> None:
        """Stop everything and save."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        for adapter in self.adapters.values():
            adapter.async_shutdown()
        if self.spoolman:
            self.spoolman.async_stop()
        for task in list(self._bound_tasks):
            task.cancel()
        self.swaps.prune()
        await self.registry.async_save_now()

    @staticmethod
    def now_iso() -> str:
        """Return now as an ISO string."""
        return dt_util.utcnow().isoformat()

    # -------------------------------------------------------------------- info

    def info(self) -> dict[str, Any]:
        """Return the respool/info payload."""
        return {
            "contract": CONTRACT_VERSION,
            "version": self.version,
            "adapters": [
                {"key": a.key, "name": a.name, "ready": a.ready, "support": a.support}
                for a in self.adapters.values()
            ],
            "spoolman": {
                "enabled": self.spoolman_url is not None,
                "read_usage": self.spoolman_reads_usage,
                "url": url_without_credentials(self.spoolman_url),
            },
            "low_threshold_pct": self.registry.threshold_pct,
        }

    # ------------------------------------------------------------------- slots

    def slots_map(self) -> dict[str, Slot]:
        """Return every slot the adapters can see, by slot id."""
        out: dict[str, Slot] = {}
        for adapter in self.adapters.values():
            try:
                slots = adapter.slots()
            except Exception:  # noqa: BLE001 - one adapter must not hide the others
                LOGGER.exception("ReSpool %s adapter failed to list slots", adapter.key)
                continue
            for slot in slots:
                out[slot.slot_id] = slot
        return out

    def public_slots(self) -> list[dict[str, Any]]:
        """Return the contract slot list."""
        result = []
        for slot_id, slot in sorted(self.slots_map().items()):
            occupant = self.registry.spool_in_slot(slot_id)
            result.append(slot.public(occupant.id if occupant else None))
        return result

    @callback
    def async_slots_changed(self) -> None:
        """Adapters call this when slot data may have changed (coalesced)."""
        if self._refresh_pending:
            return
        self._refresh_pending = True
        self.hass.loop.call_soon(self._refresh)

    @callback
    def _refresh(self) -> None:
        self._refresh_pending = False
        slots = self.slots_map()
        self.swaps.follow(slots)
        for slot, spool in self._reconcile(slots):
            self._schedule_bound(slot, spool, "printer")
        self._publish_slots()

    def _reconcile(self, slots: dict[str, Slot]) -> list[tuple[Slot, SpoolEntry]]:
        """Bind spools whose alias a printer reports; unbind emptied slots."""
        registry = self.registry
        bound: list[tuple[Slot, SpoolEntry]] = []
        for slot in slots.values():
            if slot.is_active:
                # Only the user binds an active spool; the printer can't see reels.
                continue
            occupant = registry.spool_in_slot(slot.slot_id)
            was_loaded = self._was_loaded.get(slot.slot_id)
            if slot.loaded is not None:
                self._was_loaded[slot.slot_id] = slot.loaded
            if slot.loaded is False:
                source = (occupant.record.get("slot") or {}).get("source") if occupant else None
                # Taken out, or bound by the printer itself: the binding goes.
                # Bound by the user to a slot that has been empty all along:
                # it is waiting to be loaded, so it stays.
                if occupant is not None and (was_loaded is True or source == "printer"):
                    LOGGER.debug("%s is empty; unbinding %s", slot.slot_id, occupant.id)
                    registry.set_slot(occupant.id, None)
                continue
            if slot.loaded is not True:
                continue
            match = self._reported_reel(slot)
            if match is not None:
                if occupant is not None and occupant.id != match.id:
                    registry.set_slot(occupant.id, None)
                if match.slot_id != slot.slot_id:
                    registry.set_slot(match.id, self._slot_binding(slot, "printer"))
                    bound.append((slot, match))
                continue
            if occupant is None:
                continue
            source = (occupant.record.get("slot") or {}).get("source")
            if self._holds_other_reel(slot, occupant) or (
                source == "printer" and not slot.printer_key
            ):
                LOGGER.debug("%s holds a different reel; unbinding %s", slot.slot_id, occupant.id)
                registry.set_slot(occupant.id, None)
        return bound

    def _reported_reel(self, slot: Slot) -> SpoolEntry | None:
        """Return the spool a slot says it holds, if ReSpool knows it."""
        for key, value in slot.printer_key.items():
            candidate = self.registry.find_by_printer_key(key, value)
            if candidate is not None and not candidate.archived:
                return candidate
        return None

    def _holds_other_reel(self, slot: Slot, occupant: SpoolEntry) -> bool:
        """Return True when a slot reports a different reel from the one bound to it."""
        match = self._reported_reel(slot)
        if match is not None:
            return match.id != occupant.id
        return any(
            self.registry.key_conflicts(occupant, key, value)
            for key, value in slot.printer_key.items()
        )

    def reports_other_reel(self, slot_id: str) -> bool:
        """Return True when a slot already reports another reel, before the binding follows."""
        occupant = self.registry.spool_in_slot(slot_id)
        slot = self.slots_map().get(slot_id) if occupant is not None else None
        if occupant is None or slot is None or slot.is_active or slot.loaded is not True:
            return False
        return self._holds_other_reel(slot, occupant)

    def _slot_binding(self, slot: Slot, source: str, bound_at: str | None = None) -> dict[str, Any]:
        return {
            "printer": slot.printer,
            "slot_id": slot.slot_id,
            "label": slot.label,
            "bound_at": bound_at or self.now_iso(),
            "source": source,
        }

    def _schedule_bound(self, slot: Slot, spool: SpoolEntry, source: str) -> None:
        adapter = self.adapters.get(slot.adapter)
        if adapter is None:
            return
        task = self.hass.async_create_task(
            adapter.async_spool_bound(slot, spool, source), eager_start=True
        )
        self._bound_tasks.add(task)
        task.add_done_callback(self._bound_tasks.discard)

    @callback
    def _publish_slots(self) -> None:
        slots = self.public_slots()
        encoded = json.dumps(slots, sort_keys=True, default=str)
        if encoded == self._last_slots:
            return
        self._last_slots = encoded
        self._send({"kind": "slots", "slots": slots})

    # ---------------------------------------------------------------- charging

    def charge_slot(self, slot_id: str, grams: float, source: str) -> None:
        """Charge grams to the spool in a slot; nothing if none is bound.

        Usage that straddles a swap is reported, not charged (swaps.py).
        """
        if grams <= 0:
            return
        if (gone := self.swaps.left_reel(slot_id)) is not None:
            self._usage_unassigned(slot_id, grams, source, gone)
            return
        spool = self.registry.spool_in_slot(slot_id)
        if spool is None or spool.archived:
            LOGGER.debug(
                "%.1f g used in %s, but no spool is bound; charged nothing", grams, slot_id
            )
            return
        self.registry.consume(spool.id, round(grams, 3), source, slot_id)

    def charge_shares(
        self,
        slot_id: str,
        amount: float,
        source: str,
        shares: Iterable[Share],
        *,
        full: bool = False,
    ) -> None:
        """Charge what a slot used in a print to the reels it held (adapters/shares.py).

        `amount` is in grams, or with `full` in full spools: a reel's own.
        """
        for share in shares:
            used = amount * share.part
            if share.reel is None and share.left is None:
                (self.charge_slot_fraction if full else self.charge_slot)(slot_id, used, source)
                continue
            reel = self.registry.spools.get(share.reel or share.left)
            if full:
                # A deleted reel's weight is gone; the one in the slot is the best guess.
                sized = reel or self.registry.spool_in_slot(slot_id)
                used *= sized.full_g if sized is not None else 0.0
            if used <= 0:
                continue
            if share.left is not None:
                self._usage_unassigned(slot_id, used, source, share.left)
            elif reel is not None:
                self.registry.consume(reel.id, round(used, 3), source, slot_id, share.at)

    def _reel_used(self, slot_id: str) -> SpoolEntry | None:
        """Return the reel to convert a slot's usage to grams with."""
        gone = self.swaps.left_reel(slot_id)
        spool = self.registry.spools.get(gone) if gone is not None else None
        return spool or self.registry.spool_in_slot(slot_id)

    def charge_slot_length(self, slot_id: str, length_mm: float, source: str) -> None:
        """Charge a filament length, converted with the spool's diameter and density."""
        spool = self._reel_used(slot_id)
        if spool is None or length_mm <= 0:
            LOGGER.debug(
                "%.1f mm used in %s, but no spool is bound; charged nothing", length_mm, slot_id
            )
            return
        self.charge_slot(slot_id, mm_to_grams(length_mm, spool), source)

    def charge_slot_fraction(self, slot_id: str, fraction: float, source: str) -> None:
        """Charge a fraction of the spool's full weight."""
        spool = self._reel_used(slot_id)
        if spool is None or fraction <= 0:
            LOGGER.debug(
                "%s dropped %.0f%%, no spool bound; charged nothing", slot_id, fraction * 100
            )
            return
        self.charge_slot(slot_id, fraction * spool.full_g, source)

    def _usage_unassigned(self, slot_id: str, grams: float, source: str, left: str) -> None:
        """Report usage that straddles a swap: an event, a log line and a repair notice."""
        if round(grams, 1) <= 0:
            return
        self.hass.bus.async_fire(
            EVENT_UNASSIGNED,
            {"slot_id": slot_id, "grams": round(grams, 2), "source": source, "left_id": left},
        )
        spool = self.registry.spools.get(left)
        name = spool.display_name if spool is not None else left
        slot = self.slots_map().get(slot_id)
        place = slot_id
        if slot is not None:
            printer = slot.printer or ""
            place = slot.label if slot.label.startswith(printer) else f"{printer} · {slot.label}"
        LOGGER.warning(
            "%.1f g reported for %s after %s was swapped out; charged to no spool",
            grams,
            place,
            name,
        )
        if spool is None:
            return
        self._unassigned[left] = self._unassigned.get(left, 0.0) + grams
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            ISSUE_USAGE_UNASSIGNED.format(left),
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="usage_unassigned",
            translation_placeholders={
                "grams": f"{self._unassigned[left]:.1f}",
                "spool": name,
                "slot": place,
            },
        )

    @callback
    def _usage_settled(self, spool_id: str) -> None:
        """Clear a spool's notice: it was weighed, charged by hand or deleted."""
        self._unassigned.pop(spool_id, None)
        ir.async_delete_issue(self.hass, DOMAIN, ISSUE_USAGE_UNASSIGNED.format(spool_id))

    # --------------------------------------------------------------------- ops

    async def async_apply(self, ops: list[Any], *, remember: bool = True) -> list[dict[str, Any]]:
        """Apply ops in order; repeats of a remembered op id return the stored result."""
        results = []
        for op in ops:
            op_id = op.get("op_id") if isinstance(op, dict) else None
            if remember and isinstance(op_id, str) and (stored := self.registry.op_result(op_id)):
                result = {key: value for key, value in stored.items() if key != "spool_id"}
                spool_id = stored.get("spool_id")
                if spool_id and spool_id in self.registry.spools:
                    result["spool"] = self.registry.public(spool_id)
                result["replayed"] = True
                results.append(result)
                continue
            try:
                if not isinstance(op, dict):
                    raise RecordError("each op must be an object")
                if remember and (not isinstance(op_id, str) or not op_id):
                    raise RecordError("op_id is required")
                result = await self._apply_one(op)
            except RecordError as err:
                result = {"op_id": op_id, "ok": False, "error": str(err)}
            if remember and isinstance(op_id, str) and op_id:
                stored = {key: value for key, value in result.items() if key != "spool"}
                if result.get("spool"):
                    stored["spool_id"] = result["spool"]["id"]
                self.registry.remember_op(op_id, stored)
            results.append(result)
        return results

    async def _apply_one(self, op: dict[str, Any]) -> dict[str, Any]:
        op_type = op.get("type")
        result: dict[str, Any] = {"op_id": op.get("op_id"), "ok": True, "error": None}
        registry = self.registry
        if op_type == "upsert":
            entry, created = registry.upsert(op.get("spool"))
            result["created"] = created
            self._refresh()
            spool_id = entry.id
        elif op_type == "measure":
            entry, applied = registry.measure(
                op.get("id"), op.get("measured_g"), op.get("measured_at")
            )
            if not applied:
                result["note"] = "An equal or newer measurement is already recorded; kept it."
            else:
                self._usage_settled(entry.id)
            spool_id = entry.id
        elif op_type == "assign":
            entry, extra = await self.async_assign(
                op.get("id"), op.get("slot_id"), source="app", bound_at=op.get("bound_at")
            )
            result.update(extra)
            spool_id = entry.id
        elif op_type == "unassign":
            entry = registry.get(op.get("id"))
            if entry.slot_id is not None:
                registry.set_slot(entry.id, None)
                self._publish_slots()
            spool_id = entry.id
        elif op_type == "consume":
            entry = registry.get(op.get("id"))
            source = op.get("source") or "app"
            if not isinstance(source, str):
                raise RecordError("source must be a string")
            entry = registry.consume(entry.id, op.get("grams"), source, entry.slot_id)
            self._usage_settled(entry.id)
            spool_id = entry.id
        elif op_type == "archive":
            archived_at = op["archived_at"] if "archived_at" in op else self.now_iso()
            entry = registry.archive(op.get("id"), archived_at)
            self._publish_slots()
            spool_id = entry.id
        elif op_type == "delete":
            deleted = registry.delete(op.get("id"))
            self._usage_settled(deleted)
            self._publish_slots()
            result["id"] = deleted
            return result
        else:
            raise RecordError(f"unknown op type {op_type!r}; expected one of {', '.join(OP_TYPES)}")
        result["spool"] = registry.public(spool_id)
        return result

    async def async_assign(
        self,
        spool_id: Any,
        slot_id: Any,
        *,
        source: str = "app",
        bound_at: Any = None,
    ) -> tuple[SpoolEntry, dict[str, Any]]:
        """Bind a spool to a slot and write the slot where allowed."""
        entry = self.registry.get(spool_id)
        if entry.archived:
            raise RecordError("the spool is archived; restore it first")
        if not isinstance(slot_id, str):
            raise RecordError("slot_id is required")
        slot = self.slots_map().get(slot_id)
        if slot is None:
            raise RecordError(f"unknown slot {slot_id}")
        when = parse_time(bound_at, "bound_at") if bound_at else dt_util.utcnow()
        extra: dict[str, Any] = {}
        current = entry.record.get("slot") or {}
        if current.get("bound_at") and parse_time(current["bound_at"]) > when:
            extra["note"] = "A newer binding exists for this spool; kept it."
            return entry, extra
        occupant = self.registry.spool_in_slot(slot_id)
        if occupant is not None and occupant.id != entry.id:
            occupant_at = (occupant.record.get("slot") or {}).get("bound_at")
            if occupant_at and parse_time(occupant_at) > when:
                extra["note"] = "A newer binding exists for this slot; kept it."
                return entry, extra
            self.registry.set_slot(occupant.id, None)
        self.registry.set_slot(entry.id, self._slot_binding(slot, source, when.isoformat()))
        adapter = self.adapters.get(slot.adapter)
        if source == "app" and adapter is not None:
            if slot.can_write:
                extra["write"] = await self._write(adapter, slot, entry)
            else:
                extra["write"] = {"ok": False, "skipped": True, "note": slot.write_note}
        if adapter is not None:
            try:
                await adapter.async_spool_bound(slot, entry, source)
            except Exception:  # noqa: BLE001 - a sync hook must not fail the bind
                LOGGER.exception("ReSpool %s adapter failed after binding", adapter.key)
        self._publish_slots()
        return entry, extra

    async def _write(self, adapter: Adapter, slot: Slot, entry: SpoolEntry) -> dict[str, Any]:
        try:
            async with asyncio.timeout(WRITE_TIMEOUT):
                note = await adapter.async_write_slot(slot, entry)
        except WriteError as err:
            self.async_write_refused(adapter, slot.printer, str(err))
            return {"ok": False, "error": str(err)}
        except TimeoutError:
            message = "The printer integration did not answer in time."
            self.async_write_refused(adapter, slot.printer, message)
            return {"ok": False, "error": message}
        except Exception as err:  # noqa: BLE001 - another integration's bug must not fail the op
            LOGGER.exception("The %s action failed unexpectedly", adapter.name)
            message = f"The printer integration failed: {type(err).__name__}: {err}"
            self.async_write_refused(adapter, slot.printer, message)
            return {"ok": False, "error": message}
        self.async_write_ok(adapter)
        return {"ok": True, "note": note}

    # ----------------------------------------------------------------- repairs

    @callback
    def async_write_refused(self, adapter: Adapter, printer: str | None, error: str) -> None:
        """Raise a repair issue for a refused write."""
        LOGGER.warning("ReSpool could not write to %s (%s): %s", printer, adapter.name, error)
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            ISSUE_WRITE_REFUSED.format(adapter.key),
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="write_refused",
            translation_placeholders={
                "adapter": adapter.name,
                "printer": printer or adapter.name,
                "error": error[:200],
            },
        )

    @callback
    def async_write_ok(self, adapter: Adapter) -> None:
        """Clear a refused-write issue."""
        ir.async_delete_issue(self.hass, DOMAIN, ISSUE_WRITE_REFUSED.format(adapter.key))

    # ---------------------------------------------------------- subscriptions

    def snapshot(self) -> dict[str, Any]:
        """Return the snapshot message."""
        return {
            "kind": "snapshot",
            "spools": self.registry.records(include_archived=True),
            "slots": self.public_slots(),
        }

    def _send(self, message: dict[str, Any]) -> None:
        for send in list(subscribers(self.hass)):
            try:
                send(message)
            except Exception:  # noqa: BLE001 - a broken socket must not stop the others
                LOGGER.exception("Could not send a ReSpool update")

    @callback
    def _spool_changed(self, kind: str, spool_id: str) -> None:
        if kind == "removed":
            self._send({"kind": "removed", "id": spool_id})
            self._remove_device(spool_id)
        else:
            self._send({"kind": "spool", "spool": self.registry.public(spool_id)})
            self._update_device(spool_id)
        self._publish_slots()

    # ----------------------------------------------------------------- devices

    def _update_device(self, spool_id: str) -> None:
        dev_reg = dr.async_get(self.hass)
        device = dev_reg.async_get_device_by_identifier((DOMAIN, spool_id), self.entry.entry_id)
        entry = self.registry.spools.get(spool_id)
        if device is None or entry is None:
            return
        if device.name != entry.display_name or device.model != entry.model:
            dev_reg.async_update_device(device.id, name=entry.display_name, model=entry.model)

    def _remove_device(self, spool_id: str) -> None:
        if spool_id in self.devices_removed_by_ha:
            self.devices_removed_by_ha.discard(spool_id)
            return
        dev_reg = dr.async_get(self.hass)
        device = dev_reg.async_get_device_by_identifier((DOMAIN, spool_id), self.entry.entry_id)
        if device is not None:
            dev_reg.async_remove_device(device.id)

    def _remove_stale_devices(self) -> None:
        """Remove devices of spools deleted while ReSpool was not running."""
        dev_reg = dr.async_get(self.hass)
        keep = {totals_identifier(self.entry.entry_id)} | {
            (DOMAIN, spool_id) for spool_id in self.registry.spools
        }
        for device in dr.async_entries_for_config_entry(dev_reg, self.entry.entry_id):
            if not device.identifiers & keep:
                dev_reg.async_remove_device(device.id)

    # ----------------------------------------------------------- diagnostics

    def diagnostics(self) -> dict[str, Any]:
        """Return manager details for diagnostics."""
        return {
            "version": self.version,
            "allow_writes": self.allow_writes,
            "threshold_pct": self.registry.threshold_pct,
            "spoolman_url": url_host(self.spoolman_url),
            "adapters": {key: a.diagnostics() for key, a in self.adapters.items()},
            "spoolman": self.spoolman.diagnostics() if self.spoolman else None,
            "op_log_size": self.registry.op_count,
            "swaps": dict(self.registry.swaps),
            "subscribers": len(subscribers(self.hass)),
        }

    def printer_snapshot(self) -> dict[str, Any]:
        """Return the devices, registry entries and states the adapters read.

        This is what a field report needs to replay a printer through its
        adapter (docs/FIELD_REPORTS.md): every entity of a printer integration
        ReSpool knows, every entity carrying the slot contract attribute and
        every entity an adapter follows, with their devices.
        """
        ent_reg = er.async_get(self.hass)
        dev_reg = dr.async_get(self.hass)
        platforms = {cls.domain for cls in ADAPTER_CLASSES if cls.domain}
        followed = {
            tracked.entity_id
            for adapter in self.adapters.values()
            if isinstance(adapter, EntityAdapter)
            for tracked in adapter.tracked.values()
        }
        entities: list[dict[str, Any]] = []
        entity_ids: set[str] = set()
        device_ids: set[str] = set()
        for entry in sorted(ent_reg.entities.values(), key=lambda e: e.entity_id):
            state = self.hass.states.get(entry.entity_id)
            # Only the kinds of entity an adapter reads: never a camera or an
            # image, whose picture URL carries an access token.
            if entry.domain not in SNAPSHOT_DOMAINS:
                continue
            if not (
                entry.platform in platforms
                or entry.entity_id in followed
                or (state is not None and "respool_slot_contract" in state.attributes)
            ):
                continue
            entity_ids.add(entry.entity_id)
            if entry.device_id:
                device_ids.add(entry.device_id)
            entities.append(
                {
                    "entity_id": entry.entity_id,
                    "platform": entry.platform,
                    "unique_id": entry.unique_id,
                    "translation_key": entry.translation_key,
                    "device_id": entry.device_id,
                    "disabled_by": entry.disabled_by.value if entry.disabled_by else None,
                }
            )
        devices: dict[str, dict[str, Any]] = {}
        pending = list(device_ids)
        while pending:
            device = dev_reg.async_get(pending.pop())
            if device is None or device.id in devices:
                continue
            devices[device.id] = {
                "id": device.id,
                "name": device.name,
                "name_by_user": device.name_by_user,
                "manufacturer": device.manufacturer,
                "model": device.model,
                "via_device_id": device.via_device_id,
            }
            if device.via_device_id:
                pending.append(device.via_device_id)
        states = []
        for entity_id in sorted(entity_ids | followed):
            if entity_id.split(".", 1)[0] not in SNAPSHOT_DOMAINS:
                continue
            if (state := self.hass.states.get(entity_id)) is not None:
                attributes = {k: v for k, v in state.attributes.items() if k not in SNAPSHOT_DROP}
                states.append(
                    {
                        "entity_id": entity_id,
                        "state": state.state,
                        "attributes": attributes,
                    }
                )
        # Parents first, so a replay can create them in order.
        ordered: list[dict[str, Any]] = []
        while devices:
            ready = [d for d in devices.values() if d["via_device_id"] not in devices]
            for device in sorted(ready, key=lambda d: d["id"]):
                ordered.append(devices.pop(device["id"]))
        return {"devices": ordered, "entities": entities, "states": states}

    # ------------------------------------------------------------ manual slots

    def add_manual_slot(self, name: str, printer: str | None) -> dict[str, Any]:
        """Create a manual slot and return it."""
        if ADAPTER_MANUAL not in self.adapters:
            raise RecordError("the manual adapter is turned off in ReSpool's options")
        key = self.registry.add_manual_slot(name, printer)
        self._publish_slots()
        slot_id = f"{ADAPTER_MANUAL}:{key}:manual:0:0"
        return self.slots_map()[slot_id].public(None)

    def remove_manual_slot(self, slot_id: str) -> None:
        """Remove a manual slot and unbind its spool."""
        parts = slot_id.split(":") if isinstance(slot_id, str) else []
        if len(parts) != 5 or parts[0] != ADAPTER_MANUAL:
            raise RecordError(f"{slot_id} is not a manual slot")
        self.registry.remove_manual_slot(parts[1])
        if occupant := self.registry.spool_in_slot(slot_id):
            self.registry.set_slot(occupant.id, None)
        self._publish_slots()


def check_spool_id(value: Any) -> str:
    """Validate a spool id for actions."""
    return normalise_id(value)
