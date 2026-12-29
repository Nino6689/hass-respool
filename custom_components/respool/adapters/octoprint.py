"""OctoPrint adapter (core integration `octoprint`).

Read from homeassistant 2026.12.2, homeassistant/components/octoprint:

* Sensor unique_ids are `{name}-{device_id}`, where device_id is the config
  entry's unique_id (OctoPrint's UUID) and name is the English entity name
  (sensor.py#L87-101, binary_sensor.py#L35-50). All entities sit on one device
  per config entry, identifiers `(octoprint, unique_id)` (coordinator.py#L80-94).
* `Current State-…` (translation_key `status`, sensor.py#L133-165) is an enum
  of OctoPrint's state strings: printing, paused, operational, cancelling and
  so on. The `Printing` binary sensor is not used: it goes off while paused.
* `Job Percentage-…` (sensor.py#L167-190) is the job's completion; the core
  coordinator refreshes it every 30 seconds (__init__.py#L250).

Core exposes no filament figure, so ReSpool reads one more thing itself:
`GET /api/job`, whose `job.filament.{tool}.length` is the file's filament
length in millimetres from OctoPrint's G-code analysis and
`progress.completion` the share printed (OctoPrint REST API, "Job operations"
and "Job information"). It uses the address and API key the user gives ReSpool
for that printer (a config subentry, see OctoPrintFlow), never those of the
OctoPrint integration. Without them the printer keeps its slot, but nothing is
charged, and a repair notice says so once a spool is assigned. ReSpool only
reads; it never sends a command, and the API key is never logged.

The figure is an estimate: the slicer's length times the share of the file
sent. Files printed from the printer's SD card have no analysis, so nothing is
charged for them. A printer with several tools has one active spool, charged
the sum of its tools.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
import time
from typing import Any

import aiohttp
from homeassistant.const import CONF_API_KEY, CONF_DEVICE_ID, CONF_URL, CONF_VERIFY_SSL
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from yarl import URL

from ..const import (
    ADAPTER_OCTOPRINT,
    DOMAIN as RESPOOL_DOMAIN,
    ISSUE_OCTOPRINT,
    LOGGER,
    SOURCE_PRINT,
    SUBENTRY_OCTOPRINT,
    SUPPORT_SOURCE,
)
from ..models import Slot, to_float
from .base import EntityAdapter, Tracked, active_slot_id, device_label, state_value
from .meter import UsageMeter

DOMAIN = "octoprint"
ROLES = {"Current State": "state", "Job Percentage": "progress"}
# OctoPrint states while a print is under way (sensor.py#L107-127). Cancelling
# and finishing still count: the print ends when the printer is operational.
PRINTING = {
    "starting",
    "starting_sd",
    "printing",
    "printing_sd",
    "pausing",
    "paused",
    "resuming",
    "cancelling",
    "finishing",
}
NOT_PRINTING = {
    "operational",
    "offline",
    "error",
    "offline_after_error",
    "starting_streaming",
    "printing_streaming",
    "transferring_file",
}
# Seconds between two reads of /api/job during a print.
MIN_FETCH_INTERVAL = 20.0
FETCH_TIMEOUT = 10.0
NOTE = (
    "OctoPrint has no reel reader: assign the spool you load. Each print is charged "
    "when it ends, from OctoPrint's filament estimate for the file and the share printed."
)
NOTE_CONNECT = (
    "ReSpool can't read this printer's filament use yet, so its prints are not charged. "
    "Add an OctoPrint connection on ReSpool's integration page."
)
NOTE_SPOOLMAN = (
    '"Read usage from Spoolman" is on, so ReSpool takes this spool\'s use from Spoolman '
    "(OctoPrint's Spoolman plugin) and does not count OctoPrint prints itself. Turn it "
    "off in ReSpool's options to have ReSpool count them."
)


def printing_state(value: str | None) -> bool | None:
    """Return True while printing, False when not, None when unknown."""
    if value in PRINTING:
        return True
    if value in NOT_PRINTING:
        return False
    return None


class OctoPrintError(Exception):
    """OctoPrint could not be read.

    `reason` is the error key the config flow shows. The text goes in
    diagnostics, so it never holds the address or the key.
    """

    def __init__(self, reason: str, message: str) -> None:
        """Initialise with the reason and a short text."""
        super().__init__(message)
        self.reason = reason


def job_url(address: str) -> URL:
    """Return the /api/job address of an OctoPrint."""
    return URL(address.rstrip("/")) / "api" / "job"


async def async_read_job(hass: HomeAssistant, connection: Mapping[str, Any]) -> dict[str, Any]:
    """Return OctoPrint's /api/job answer; raise OctoPrintError when there is none."""
    session = async_get_clientsession(hass, verify_ssl=bool(connection.get(CONF_VERIFY_SSL, True)))
    try:
        async with asyncio.timeout(FETCH_TIMEOUT):
            # Not followed elsewhere: the key would go along to the other address.
            response = await session.get(
                job_url(connection[CONF_URL]),
                headers={"X-Api-Key": connection[CONF_API_KEY]},
                allow_redirects=False,
            )
            if 300 <= response.status < 400:
                raise OctoPrintError("redirected", f"OctoPrint answered {response.status}")
            if response.status in (401, 403):
                raise OctoPrintError("invalid_auth", f"OctoPrint answered {response.status}")
            if response.status != 200:
                raise OctoPrintError("not_octoprint", f"OctoPrint answered {response.status}")
            body = await response.json(content_type=None)
    except (aiohttp.ClientError, TimeoutError) as err:
        # The error's text can hold the address; keep only its kind.
        raise OctoPrintError("cannot_connect", type(err).__name__) from err
    except ValueError as err:
        raise OctoPrintError("not_octoprint", type(err).__name__) from err
    if (
        not isinstance(body, dict)
        or "job" not in body
        or not isinstance(body["job"], dict | None)
        or not isinstance(body.get("progress"), dict | None)
    ):
        raise OctoPrintError("not_octoprint", "The answer has no job")
    return body


def used_estimate_mm(body: Any) -> float | None:
    """Return the filament used so far by a job, in mm, or None when unknown."""
    if not isinstance(body, dict):
        return None
    filament = (body.get("job") or {}).get("filament")
    if not isinstance(filament, dict):
        return None
    lengths = [
        length
        for tool in filament.values()
        if isinstance(tool, dict) and (length := to_float(tool.get("length"))) is not None
    ]
    total = sum(length for length in lengths if length > 0)
    completion = to_float((body.get("progress") or {}).get("completion"))
    if total <= 0 or completion is None:
        return None
    return total * min(max(completion, 0.0), 100.0) / 100.0


def job_summary(body: Any) -> dict[str, Any]:
    """Return the parts of an /api/job answer ReSpool uses, in the same shape.

    Diagnostics carry this so a field report can be replayed; the file name
    and path are left out.
    """
    if not isinstance(body, dict):
        return {}
    job = body.get("job") if isinstance(body.get("job"), dict) else {}
    progress = body.get("progress") if isinstance(body.get("progress"), dict) else {}
    filament = job.get("filament") if isinstance(job.get("filament"), dict) else None
    return {
        "job": {
            "filament": None
            if filament is None
            else {
                str(tool): {"length": value.get("length")}
                for tool, value in filament.items()
                if isinstance(value, dict)
            }
        },
        "progress": {"completion": progress.get("completion")},
        "state": body.get("state"),
    }


class OctoPrintAdapter(EntityAdapter):
    """One active spool per OctoPrint printer, charged from the job's filament estimate."""

    key = ADAPTER_OCTOPRINT
    name = "OctoPrint"
    domain = DOMAIN
    support = SUPPORT_SOURCE

    def __init__(self, hass: HomeAssistant, manager) -> None:
        """Initialise the adapter."""
        super().__init__(hass, manager)
        self.meters: dict[str, UsageMeter] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._last_fetch: dict[str, float] = {}
        self.errors: dict[str, str] = {}
        self._ending: set[str] = set()
        # The last /api/job answer per printer, without file names (diagnostics).
        self.jobs: dict[str, dict[str, Any]] = {}

    def classify(
        self, entry: er.RegistryEntry, device: dr.DeviceEntry | None
    ) -> tuple[tuple[Any, ...], str] | None:
        """Recognise the state and job percentage sensors."""
        if entry.domain != "sensor" or entry.device_id is None:
            return None
        name = str(entry.unique_id or "").split("-", 1)[0]
        role = ROLES.get(name)
        if role is None and entry.translation_key == "status":
            role = "state"
        if role is None:
            return None
        return ("printer", entry.device_id), role

    @callback
    def async_shutdown(self) -> None:
        """Stop settle timers and reads in flight too, and take back the notices."""
        for meter in self.meters.values():
            meter.async_shutdown()
        for task in list(self._tasks):
            task.cancel()
        for group in self.groups():
            self._notice(group[1], None)
        super().async_shutdown()

    # ------------------------------------------------------------- connection

    async def async_setup(self) -> None:
        """Follow the spools too: the notices depend on what is assigned."""
        self._unsubs.append(self.manager.registry.async_add_listener(self._spool_changed))
        await super().async_setup()

    @callback
    def _spool_changed(self, kind: str, spool_id: str) -> None:
        """A spool was assigned, taken out, or got its Spoolman id."""
        for group in self.groups():
            self._check_connected(group[1])

    def _connection(self, device_id: str) -> Mapping[str, Any] | None:
        """Return the address and key the user gave ReSpool for a printer."""
        for subentry in self.manager.entry.subentries.values():
            if (
                subentry.subentry_type == SUBENTRY_OCTOPRINT
                and subentry.data[CONF_DEVICE_ID] == device_id
            ):
                return subentry.data
        return None

    @callback
    def _notice(self, device_id: str, key: str | None) -> None:
        """Show a repair notice about a printer's connection, or clear it."""
        issue_id = ISSUE_OCTOPRINT.format(device_id)
        if key is None:
            ir.async_delete_issue(self.hass, RESPOOL_DOMAIN, issue_id)
            return
        ir.async_create_issue(
            self.hass,
            RESPOOL_DOMAIN,
            issue_id,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=key,
            translation_placeholders={"printer": device_label(self.device(device_id)) or self.name},
        )

    @callback
    def _check_connected(self, device_id: str) -> None:
        """Say so when a spool is assigned to a printer ReSpool can't read."""
        if self._connection(device_id) is not None:
            return
        assigned = self.manager.registry.spool_in_slot(active_slot_id(self.key, device_id))
        needed = assigned is not None and not self._spoolman_charges(device_id)
        self._notice(device_id, "octoprint_not_connected" if needed else None)

    # ------------------------------------------------------------------ slots

    def _spoolman_charges(self, device_id: str) -> bool:
        """Return True when ReSpool takes the bound spool's use from Spoolman instead."""
        if not self.manager.spoolman_reads_usage:
            return False
        spool = self.manager.registry.spool_in_slot(active_slot_id(self.key, device_id))
        return spool is not None and bool((spool.record.get("aliases") or {}).get("spoolman_id"))

    def slots(self) -> list[Slot]:
        """Return one active slot per OctoPrint printer."""
        out = []
        for group in self.groups():
            device_id = group[1]
            if "state" not in self.roles(group):
                continue
            if self._spoolman_charges(device_id):
                note = NOTE_SPOOLMAN
            else:
                note = NOTE if self._connection(device_id) else NOTE_CONNECT
            out.append(
                self.active_slot(device_id, device_label(self.device(device_id)), write_note=note)
            )
        return out

    # ------------------------------------------------------------ consumption

    def usage_live(self, slot_id: str) -> bool:
        """Behind while OctoPrint can't be reached."""
        return self.reporting(("printer", slot_id.split(":")[1]), "state")

    def reel_leaves(self, slot_id: str, spool_id: str, late: bool) -> bool:
        """Charge the reel what the open print was seen to use."""
        if (meter := self.meters.get(slot_id.split(":")[1])) is not None:
            meter.release()
        return True

    def _meter(self, device_id: str) -> UsageMeter:
        meter = self.meters.get(device_id)
        if meter is None:

            def charge(length_mm: float) -> None:
                self._charge(device_id, length_mm)

            meter = UsageMeter(
                self,
                device_id,
                per_print=True,
                charge=charge,
                slot_id=active_slot_id(self.key, device_id),
            )
            self.meters[device_id] = meter
        return meter

    def _charge(self, device_id: str, length_mm: float) -> None:
        slot_id = active_slot_id(self.key, device_id)
        if self._spoolman_charges(device_id):
            LOGGER.debug(
                "%.0f mm used on %s; read from Spoolman instead (option on)", length_mm, slot_id
            )
            return
        self.manager.charge_slot_length(slot_id, length_mm, SOURCE_PRINT)

    def _start(self, device_id: str) -> None:
        """Open a print: the estimate starts again from zero."""
        meter = self._meter(device_id)
        job = meter.job
        if job is None or job.get("ending"):
            meter.data["last"] = 0.0
        meter.printing(True)

    async def _fetch(self, device_id: str) -> None:
        """Read the job's estimate from OctoPrint and feed it to the meter."""
        if (connection := self._connection(device_id)) is None:
            return
        self._last_fetch[device_id] = time.monotonic()
        try:
            body = await async_read_job(self.hass, connection)
        except OctoPrintError as err:
            self.errors[device_id] = str(err)
            if err.reason == "invalid_auth":
                self._notice(device_id, "octoprint_refused")
            return
        self.errors.pop(device_id, None)
        self._notice(device_id, None)
        self.jobs[device_id] = job_summary(body)
        self._meter(device_id).reading(used_estimate_mm(body))

    async def _fetch_then_end(self, device_id: str) -> None:
        """Take the final figure, then close the print."""
        try:
            await self._fetch(device_id)
        finally:
            self._ending.discard(device_id)
        self._meter(device_id).printing(False)

    def _spawn(self, coro: Any, device_id: str) -> None:
        task = self.hass.async_create_task(coro, f"respool_octoprint_{device_id}")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def on_discovered(self) -> None:
        """Catch up on prints that went on, or ended, while ReSpool was not running."""
        for group in self.groups():
            roles = self.roles(group)
            if "state" not in roles:
                continue
            device_id = group[1]
            self._check_connected(device_id)
            active = printing_state(state_value(self.get_state(roles["state"])))
            meter = self._meter(device_id)
            if active and meter.job is None:
                # Started while ReSpool was not running: count it from zero.
                self._start(device_id)
            else:
                meter.resume(None, active)
            if active:
                self._spawn(self._fetch(device_id), device_id)

    def on_state_change(
        self, tracked: Tracked, old_state: State | None, new_state: State | None
    ) -> None:
        """Follow the print, read the estimate as it goes and charge it when it ends."""
        device_id = tracked.group[1]
        meter = self._meter(device_id)
        if tracked.role == "progress":
            job = meter.job
            last = self._last_fetch.get(device_id, 0.0)
            if (
                job is not None
                and not job.get("ending")
                and time.monotonic() - last >= MIN_FETCH_INTERVAL
            ):
                self._spawn(self._fetch(device_id), device_id)
            return
        active = printing_state(state_value(new_state))
        if active is True:
            self._start(device_id)
            self._spawn(self._fetch(device_id), device_id)
        elif (
            active is False
            and meter.job is not None
            and not meter.job.get("ending")
            and device_id not in self._ending
        ):
            self._ending.add(device_id)
            self._spawn(self._fetch_then_end(device_id), device_id)

    def diagnostics(self) -> dict[str, Any]:
        """Return adapter details, with each printer's open print and last read error."""
        return super().diagnostics() | {
            "connected": {
                group[1]: self._connection(group[1]) is not None for group in self.groups()
            },
            "meters": {key: meter.data for key, meter in self.meters.items()},
            "errors": dict(self.errors),
            "jobs": dict(self.jobs),
        }
