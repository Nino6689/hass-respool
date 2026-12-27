"""Bambu Lab AMS adapter (integration domain `bambu_lab`, greghesp/ha-bambulab).

Shapes relied on, read from greghesp/ha-bambulab main at
7000afec7de96de3cc42cc89c454ab31826cee19 (identical in release v3.0.1,
08632ec43b80060a301364b83d04cab950d87b5a):

* Tray sensors: key `tray_N`, translation_key `tray`, unique_id
  `{device_type}_{serial}_AMS_{ams_serial}_tray_N` (sensor.py#L332,
  definitions.py#L1417-1440). They sit on an AMS device named
  `{device_type}_{serial}_AMS_{n}` (n = index + 1 below 128, raw index from
  128, `AMS_3H`/`AMS_3P` for rack units; pybambu/models.py#L5387-5391) whose
  via_device is the printer (coordinator.py#L1444-1461).
* External spool: unique_id `{device_type}_{serial}_ExternalSpool{suffix}_external_spool`
  with suffix "" or "2" (sensor.py#L366, #L127-139).
* Tray attributes (definitions.py#L1383-1414): `color` (#RRGGBBAA), `type`,
  `empty`, `remain` (percent, -1 when unknown), `remain_enabled`, `tag_uid`,
  `tray_uuid`, `tray_weight`, `nozzle_temp_min/max`, `filament_id`, `k_value`.
  State is the filament name, "Empty" or "?".
* Printer sensors (unique_id `{serial}_{key}`, sensor.py#L197):
  `print_status` (running, pause, finish, failed, idle, prepare, slicing,
  init, offline; definitions.py#L705-712), `print_progress` (%),
  `print_weight` (g) whose attributes map "AMS 1 Tray 1", "AMS HT 1",
  "AMS 3H Tray 1", "External Spool" or "External Spool 2" to grams
  (pybambu/models.py#L1530-1547, #L1811-1822).
* Binary sensor `developer_lan_mode` (unique_id `{serial}_developer_lan_mode`,
  definitions.py#L340-351): on when the firmware does not demand signed MQTT,
  i.e. writes are allowed (coordinator.py#L486-497 blocks every write
  otherwise).
* Action `bambu_lab.set_filament` with `entity_id`, `tray_info_idx`,
  `tray_color` (RRGGBBAA), `tray_type`, `nozzle_temp_min`, `nozzle_temp_max`,
  all required (services.yaml#L232-288). It reports failure only in the log.
"""

from __future__ import annotations

import re
from typing import Any

from homeassistant.core import State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
import voluptuous as vol

from ..const import ADAPTER_BAMBU
from ..models import Slot, SpoolEntry, to_float
from .base import EntityAdapter, Tracked, WriteError, device_label, state_value
from .common import hex6, material_base
from .shares import PrintShares

DOMAIN = "bambu_lab"
TRAY_RE = re.compile(r"_tray_([1-9])$")
EXT_RE = re.compile(r"_ExternalSpool(\d*)_external_spool$")
AMS_NAME_RE = re.compile(r"_AMS_(\d+)$")
RACK_NAME_RE = re.compile(r"_(AMS_3[HP])$", re.IGNORECASE)
PRINTER_KEYS = {
    "sensor": {"print_status": "status", "print_progress": "progress", "print_weight": "weight"},
    "binary_sensor": {"developer_lan_mode": "devmode"},
}
RUNNING = {"running", "pause", "prepare", "slicing", "init"}
FINISHED = "finish"
STOPPED = {"failed", "idle"}
OFFLINE = "offline"
WRITE_NOTE = "Needs LAN Mode with Developer Mode on this printer."

# Bambu's generic filament profiles (pybambu/filaments.json at the commit above).
GENERIC_PROFILES: tuple[tuple[str, str, str], ...] = (
    # (material prefix after punctuation is removed, tray_info_idx, tray_type)
    ("PLACF", "GFL98", "PLA-CF"),
    ("PLASILK", "GFL96", "PLA"),
    ("PLAHS", "GFL95", "PLA"),
    ("PLAHIGHSPEED", "GFL95", "PLA"),
    ("PLA", "GFL99", "PLA"),
    ("PETGCF", "GFG98", "PETG-CF"),
    ("PETGHF", "GFG96", "PETG"),
    ("PCTG", "GFG97", "PCTG"),
    ("PETG", "GFG99", "PETG"),
    ("PET", "GFG99", "PETG"),
    ("ABS", "GFB99", "ABS"),
    ("ASA", "GFB98", "ASA"),
    ("PACF", "GFN98", "PA-CF"),
    ("PA", "GFN99", "PA"),
    ("NYLON", "GFN99", "PA"),
    ("PC", "GFC99", "PC"),
    ("TPU", "GFU99", "TPU"),
    ("PVA", "GFS99", "PVA"),
    ("HIPS", "GFS98", "HIPS"),
    ("PP", "GFP97", "PP"),
)
DEFAULT_NOZZLE = {
    "PLA": (190, 230),
    "PLA-CF": (210, 240),
    "PETG": (220, 260),
    "PETG-CF": (230, 260),
    "PCTG": (230, 260),
    "ABS": (240, 270),
    "ASA": (240, 270),
    "PA": (260, 290),
    "PA-CF": (260, 290),
    "PC": (260, 290),
    "TPU": (200, 230),
    "PVA": (190, 210),
    "HIPS": (220, 250),
    "PP": (200, 240),
}
ZERO_RE = re.compile(r"^0*$")


def profile_for(material: str | None) -> tuple[str, str] | None:
    """Return (tray_info_idx, tray_type) of the generic profile for a material."""
    base = material_base(material)
    for prefix, idx, tray_type in GENERIC_PROFILES:
        if base.startswith(prefix):
            return idx, tray_type
    return None


def _real_id(value: Any) -> str | None:
    """Return an RFID id, or None for empty or all-zero placeholders."""
    if not isinstance(value, str) or not value.strip() or ZERO_RE.match(value.strip()):
        return None
    return value.strip()


def weight_key_to_position(name: str) -> tuple[str, int, int] | None:
    """Map a print_weight attribute name to (unit kind, unit index, tray index)."""
    if match := re.fullmatch(r"AMS (\d+) Tray (\d+)", name):
        return "ams", int(match.group(1)) - 1, int(match.group(2)) - 1
    if match := re.fullmatch(r"AMS HT (\d+)", name):
        return "ams", 127 + int(match.group(1)), 0
    if match := re.fullmatch(r"(AMS 3[HP]) Tray (\d+)", name):
        return match.group(1).replace(" ", "_").lower(), 0, int(match.group(2)) - 1
    if name == "External Spool":
        return "ext", 0, 0
    if name == "External Spool 2":
        return "ext", 1, 0
    return None


class BambuAdapter(EntityAdapter):
    """AMS trays and external spools from ha-bambulab."""

    key = ADAPTER_BAMBU
    name = "Bambu Lab"
    domain = DOMAIN

    def classify(
        self, entry: er.RegistryEntry, device: dr.DeviceEntry | None
    ) -> tuple[tuple[Any, ...], str] | None:
        """Recognise trays, external spools and the printer sensors used for jobs."""
        unique_id = str(entry.unique_id or "")
        if entry.domain == "sensor" and (match := TRAY_RE.search(unique_id)):
            if entry.translation_key not in (None, "tray"):
                return None
            position = self._unit_position(device)
            if position is None:
                return None
            printer_id, kind, unit_index = position
            return ("tray", printer_id, kind, unit_index, int(match.group(1)) - 1), "tray"
        if entry.domain == "sensor" and (match := EXT_RE.search(unique_id)):
            printer_id = (
                device.via_device_id if device and device.via_device_id else entry.device_id
            )
            if printer_id is None:
                return None
            index = 1 if match.group(1) == "2" else 0
            return ("tray", printer_id, "ext", index, 0), "tray"
        for key, role in PRINTER_KEYS.get(entry.domain, {}).items():
            if entry.translation_key == key or unique_id.endswith(f"_{key}"):
                if entry.device_id is None:
                    return None
                return ("printer", entry.device_id), role
        return None

    @staticmethod
    def _unit_position(device: dr.DeviceEntry | None) -> tuple[str, str, int] | None:
        """Return (printer device id, unit kind, unit index) for an AMS device."""
        if device is None:
            return None
        printer_id = device.via_device_id or device.id
        name = device.name or ""
        if match := AMS_NAME_RE.search(name):
            number = int(match.group(1))
            return printer_id, "ams", number - 1 if number < 128 else number
        if match := RACK_NAME_RE.search(name):
            return printer_id, match.group(1).lower(), 0
        # Unknown naming: the AMS device itself keeps the slot id stable.
        return device.id, "ams", 0

    @staticmethod
    def _slot_id(group: tuple[Any, ...]) -> str:
        _, printer_id, kind, unit_index, tray_index = group
        return f"{ADAPTER_BAMBU}:{printer_id}:{kind}:{unit_index}:{tray_index}"

    def _printer_roles(self, printer_id: str) -> dict[str, Tracked]:
        return self.roles(("printer", printer_id))

    def _writable(self, printer_id: str) -> tuple[bool, str]:
        if not self.allow_writes:
            return False, "Printer writes are turned off in ReSpool's options."
        devmode = self._printer_roles(printer_id).get("devmode")
        if devmode is None or state_value(self.get_state(devmode)) != "on":
            return False, WRITE_NOTE
        if not self.hass.services.has_service(DOMAIN, "set_filament"):
            return False, "The Bambu Lab integration offers no set_filament action."
        return True, WRITE_NOTE

    def slots(self) -> list[Slot]:
        """Return a slot per AMS tray and external spool."""
        out = []
        for group in self.groups():
            if group[0] != "tray":
                continue
            tracked = self.roles(group)["tray"]
            _, printer_id, kind, unit_index, tray_index = group
            state = self.get_state(tracked)
            attrs = state.attributes if state is not None else {}
            value = state_value(state)
            if kind == "ext":
                unit = "External spool" if unit_index == 0 else "External spool 2"
                label = unit
            else:
                unit_device = self.device(tracked.device_id)
                model = unit_device.model if unit_device and unit_device.model else "AMS"
                if kind == "ams" and unit_index < 128:
                    unit = f"{model} {unit_index + 1}"
                elif kind == "ams":
                    unit = f"{model} {unit_index - 127}"
                else:
                    unit = model
                label = f"{unit} · Slot {tray_index + 1}"
            loaded = None if value is None else not (attrs.get("empty") is True or value == "Empty")
            material = attrs.get("type") if loaded else None
            if material in ("Empty", "?", ""):
                material = None
            remain = to_float(attrs.get("remain"))
            pct = remain if loaded and remain is not None and remain >= 0 else None
            if attrs.get("remain_enabled") is False:
                pct = None
            key: dict[str, str] = {}
            if loaded:
                if tray_uuid := _real_id(attrs.get("tray_uuid")):
                    key["bambu_tray_uuid"] = tray_uuid
                if tag_uid := _real_id(attrs.get("tag_uid")):
                    key["bambu_tag_uid"] = tag_uid
            can_write, note = self._writable(printer_id)
            out.append(
                Slot(
                    slot_id=self._slot_id(group),
                    adapter=self.key,
                    printer=device_label(self.device(printer_id)),
                    unit=unit,
                    label=label,
                    loaded=loaded,
                    material=material,
                    color_hex=hex6(attrs.get("color")) if loaded else None,
                    reported_remaining_pct=pct,
                    printer_key=key,
                    can_write=can_write,
                    write_note=note,
                    context={"entity_id": tracked.entity_id, "printer_device_id": printer_id},
                )
            )
        return out

    # ------------------------------------------------------------ consumption

    def usage_live(self, slot_id: str) -> bool:
        """Behind while the print status is unavailable or says the printer is offline."""
        status = self._printer_roles(slot_id.split(":")[1]).get("status")
        return status is None or state_value(self.get_state(status)) not in (None, OFFLINE)

    def reel_leaves(self, slot_id: str, spool_id: str, late: bool) -> bool:
        """Note how far the print had got: all its grams arrive at once, at the end."""
        printer_id = slot_id.split(":")[1]
        if self._job(printer_id) is not None:
            for shares in self._shares(printer_id):
                shares.leaves(slot_id, spool_id, late)
        return False

    def _shares(self, printer_id: str) -> tuple[PrintShares, PrintShares]:
        """Return the open print's shares, by progress and by drops in remain."""
        return PrintShares(self, printer_id), PrintShares(self, f"{printer_id}:remain")

    def _feeding(self, printer_id: str) -> str | None:
        """Return the slot that is feeding, when exactly one tray says so."""
        active = [
            self._slot_id(tracked.group)
            for tracked in self.tracked.values()
            if tracked.role == "tray"
            and tracked.group[1] == printer_id
            and (state := self.get_state(tracked)) is not None
            and state.attributes.get("active") is True
        ]
        return active[0] if len(active) == 1 else None

    def _job(self, printer_id: str) -> dict[str, Any] | None:
        return self.state.setdefault("jobs", {}).get(printer_id)

    def _set_job(self, printer_id: str, job: dict[str, Any] | None) -> None:
        jobs = self.state.setdefault("jobs", {})
        if job is None:
            jobs.pop(printer_id, None)
        else:
            jobs[printer_id] = job
        self.save_state()

    def _print_weights(self, printer_id: str) -> dict[str, float]:
        weight = self._printer_roles(printer_id).get("weight")
        state = self.get_state(weight)
        if state is None:
            return {}
        out = {}
        for name, grams in state.attributes.items():
            value = to_float(grams)
            if value and value > 0 and weight_key_to_position(str(name)):
                out[str(name)] = value
        return out

    def on_state_change(
        self, tracked: Tracked, old_state: State | None, new_state: State | None
    ) -> None:
        """Follow jobs on the printer sensors and remain drops on the trays."""
        if tracked.group[0] == "printer":
            self._printer_changed(tracked, old_state, new_state)
        elif tracked.role == "tray":
            self._tray_changed(tracked, old_state, new_state)

    def _printer_changed(
        self, tracked: Tracked, old_state: State | None, new_state: State | None
    ) -> None:
        printer_id = tracked.group[1]
        job = self._job(printer_id)
        if tracked.role == "weight" and job is not None:
            weights = self._print_weights(printer_id)
            if weights:
                job["weights"] = weights
                self.save_state()
            return
        if tracked.role == "progress" and job is not None:
            progress = to_float(state_value(new_state))
            if progress is not None:
                job["progress"] = progress
                self._shares(printer_id)[0].reached(progress, self._feeding(printer_id))
                self.save_state()
            return
        if tracked.role != "status":
            return
        status = state_value(new_state)
        if status in RUNNING and job is None:
            progress_tracked = self._printer_roles(printer_id).get("progress")
            progress = to_float(state_value(self.get_state(progress_tracked))) or 0.0
            self._set_job(
                printer_id,
                {
                    "weights": self._print_weights(printer_id),
                    "progress": progress,
                    "remain_drops": {},
                },
            )
            for shares in self._shares(printer_id):
                shares.start()
            self._shares(printer_id)[0].reached(progress, self._feeding(printer_id))
        elif job is not None and (status == FINISHED or status in STOPPED):
            self._finish_job(printer_id, job, status == FINISHED)

    def _finish_job(self, printer_id: str, job: dict[str, Any], completed: bool) -> None:
        self._set_job(printer_id, None)
        weights = job.get("weights") or {}
        by_progress, by_remain = self._shares(printer_id)
        if completed and "progress" in self._printer_roles(printer_id):
            by_progress.reached(100.0, self._feeding(printer_id))
        if weights:
            factor = 1.0 if completed else max(0.0, min(100.0, job.get("progress", 0.0))) / 100.0
            for name, grams in weights.items():
                position = weight_key_to_position(name)
                if position is None or grams * factor <= 0:
                    continue
                kind, unit_index, tray_index = position
                slot_id = self._slot_id(("tray", printer_id, kind, unit_index, tray_index))
                self.manager.charge_shares(
                    slot_id, grams * factor, self.key, by_progress.split(slot_id)
                )
            return
        # The job carried no per-tray weights (e.g. a print from the SD card):
        # fall back to the trays' remain drops seen during the job.
        for slot_id, fraction in (job.get("remain_drops") or {}).items():
            self.manager.charge_shares(
                slot_id, fraction, self.key, by_remain.split(slot_id), full=True
            )

    def _tray_changed(
        self, tracked: Tracked, old_state: State | None, new_state: State | None
    ) -> None:
        if old_state is None or new_state is None:
            return
        old_remain = to_float(old_state.attributes.get("remain"))
        new_remain = to_float(new_state.attributes.get("remain"))
        if old_remain is None or new_remain is None or old_remain < 0 or new_remain < 0:
            return
        if new_remain >= old_remain:
            return
        # Only the same reel: a different tray_uuid means a swap, not usage.
        if _real_id(old_state.attributes.get("tray_uuid")) != _real_id(
            new_state.attributes.get("tray_uuid")
        ):
            return
        fraction = (old_remain - new_remain) / 100.0
        slot_id = self._slot_id(tracked.group)
        printer_id = tracked.group[1]
        roles = self._printer_roles(printer_id)
        job = self._job(printer_id)
        if "weight" in roles and "status" in roles:
            if job is not None:
                drops = job.setdefault("remain_drops", {})
                drops[slot_id] = drops.get(slot_id, 0.0) + fraction
                self._shares(printer_id)[1].fed(fraction, slot_id)
                self.save_state()
            # Outside a job a remain drop is a recalibration; print weights
            # are the source of truth on this printer.
            return
        self.manager.charge_slot_fraction(slot_id, fraction, self.key)

    # ---------------------------------------------------------------- writes

    async def async_write_slot(self, slot: Slot, spool: SpoolEntry) -> str | None:
        """Set the tray's filament through bambu_lab.set_filament."""
        if not self.hass.services.has_service(DOMAIN, "set_filament"):
            raise WriteError("The Bambu Lab integration has no set_filament action.")
        profile = profile_for(spool.record.get("material"))
        if profile is None:
            raise WriteError(
                f"No generic Bambu profile for {spool.record.get('material') or 'this material'}."
            )
        color = spool.record.get("color_hex")
        if not color:
            raise WriteError("The spool has no colour to send.")
        idx, tray_type = profile
        low, high = DEFAULT_NOZZLE.get(tray_type, (190, 250))
        nozzle_min = int(to_float(spool.record.get("nozzle_min_c")) or low)
        nozzle_max = int(to_float(spool.record.get("nozzle_max_c")) or high)
        nozzle_min = max(160, min(300, nozzle_min))
        nozzle_max = max(nozzle_min, min(300, nozzle_max))
        try:
            await self.hass.services.async_call(
                DOMAIN,
                "set_filament",
                {
                    "entity_id": slot.context["entity_id"],
                    "tray_info_idx": idx,
                    "tray_color": f"{color.lstrip('#').upper()}FF",
                    "tray_type": tray_type,
                    "nozzle_temp_min": nozzle_min,
                    "nozzle_temp_max": nozzle_max,
                },
                blocking=True,
            )
        except (HomeAssistantError, vol.Invalid) as err:
            raise WriteError(str(err) or type(err).__name__) from err
        return (
            f"Sent {tray_type} {color} ({idx}). Bambu Lab reports a refused write only "
            "in its log, so check the printer."
        )
