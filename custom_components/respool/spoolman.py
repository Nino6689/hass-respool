"""Spoolman mirror: push ReSpool records to Spoolman, read usage back.

API shapes from Donkie/Spoolman master at
590fa01c41d1d2abccf8f52db369e14a9bac1b09 (= v0.27.1 API):

* `GET /api/v1/info` returns `version` and more (api/v1/models.py#L847-873).
* `POST /api/v1/field/spool/{key}` registers an extra field; body
  `{"name", "field_type"}`; upsert, but the type can't change.
* Extra field values are JSON-encoded strings (api/v1/models.py#L54-83) and
  unregistered keys are refused with 400.
* Filament create needs `density` and `diameter`; `color_hex` without `#`
  (api/v1/filament.py#L43-185). Spool create needs `filament_id`; PATCH
  takes `remaining_weight` and turns it into `used_weight`
  (api/v1/spool.py#L101-160). Errors are `{"message": ...}` with 404 for a
  missing item, or FastAPI's 422 for validation.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import timedelta
import json
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import aiohttp
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.event import async_call_later, async_track_time_interval

from .adapters.common import density_for
from .const import DOMAIN, ISSUE_SPOOLMAN_UNREACHABLE, LOGGER
from .models import SpoolEntry, to_float

if TYPE_CHECKING:
    from .manager import RespoolManager

REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=15)
SYNC_INTERVAL = timedelta(seconds=60)
EXTRA_KEY = "respool_id"
USE_EPSILON_G = 0.05


class SpoolmanError(Exception):
    """Spoolman could not be reached or refused a request."""

    def __init__(self, message: str, status: int | None = None) -> None:
        """Initialise with an optional HTTP status."""
        super().__init__(message)
        self.status = status


class NotSpoolman(SpoolmanError):
    """The server answered, but not like Spoolman."""


def normalise_url(url: str) -> str:
    """Strip whitespace and trailing slashes; require http(s)."""
    cleaned = url.strip().rstrip("/")
    parts = urlsplit(cleaned)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError("invalid_url")
    return cleaned


def url_without_credentials(url: str | None) -> str | None:
    """Return the URL without any user:password@ part (it is shown to non-admins)."""
    if not url:
        return None
    parts = urlsplit(url)
    host = parts.hostname or ""
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://{host}{port}{parts.path}"


def url_host(url: str | None) -> str | None:
    """Return only scheme and host of a URL (for logs and diagnostics)."""
    if not url:
        return None
    parts = urlsplit(url)
    host = parts.hostname or ""
    port = f":{parts.port}" if parts.port else ""
    return f"{parts.scheme}://{host}{port}"


class SpoolmanClient:
    """A small async client for the parts of the Spoolman API ReSpool uses."""

    def __init__(self, session: aiohttp.ClientSession, url: str) -> None:
        """Initialise the client."""
        self._session = session
        self._base = f"{url.rstrip('/')}/api/v1"

    async def request(
        self,
        method: str,
        path: str,
        *,
        payload: Any = None,
        params: dict[str, str] | None = None,
    ) -> Any:
        """Send a request and return the decoded JSON."""
        try:
            async with self._session.request(
                method,
                f"{self._base}{path}",
                json=payload,
                params=params,
                timeout=REQUEST_TIMEOUT,
            ) as resp:
                text = await resp.text()
                if resp.status >= 400:
                    message = text
                    try:
                        body = json.loads(text)
                        message = body.get("message") or body.get("detail") or text
                    except ValueError, AttributeError:
                        pass
                    raise SpoolmanError(
                        f"HTTP {resp.status} on {method} {path}: {message}", resp.status
                    )
                if not text:
                    return None
                try:
                    return json.loads(text)
                except ValueError as err:
                    raise NotSpoolman(f"{method} {path} did not return JSON") from err
        except (aiohttp.ClientError, TimeoutError) as err:
            raise SpoolmanError(f"{type(err).__name__}: {err}") from err

    async def info(self) -> dict[str, Any]:
        """Return /info; raise NotSpoolman if it doesn't look like Spoolman."""
        data = await self.request("GET", "/info")
        if not isinstance(data, dict) or "version" not in data:
            raise NotSpoolman("/api/v1/info has no version")
        return data

    async def ensure_extra_field(self) -> None:
        """Register the respool_id text field on spools."""
        fields = await self.request("GET", "/field/spool")
        if isinstance(fields, list) and any(f.get("key") == EXTRA_KEY for f in fields):
            return
        await self.request(
            "POST",
            f"/field/spool/{EXTRA_KEY}",
            payload={"name": "ReSpool ID", "field_type": "text"},
        )

    async def list(self, kind: str, params: dict[str, str] | None = None) -> list[dict[str, Any]]:
        """List vendors, filaments or spools."""
        data = await self.request("GET", f"/{kind}", params=params)
        return data if isinstance(data, list) else []

    async def create(self, kind: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Create a vendor, filament or spool."""
        return await self.request("POST", f"/{kind}", payload=payload)

    async def patch(self, kind: str, item_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        """Patch a vendor, filament or spool."""
        return await self.request("PATCH", f"/{kind}/{item_id}", payload=payload)


async def async_validate_spoolman(hass: HomeAssistant, url: str) -> dict[str, Any]:
    """Validate a Spoolman URL with GET /api/v1/info."""
    client = SpoolmanClient(async_get_clientsession(hass), url)
    return await client.info()


def _extra_respool_id(spool: dict[str, Any]) -> str | None:
    raw = (spool.get("extra") or {}).get(EXTRA_KEY)
    if not raw:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return value if isinstance(value, str) else None


class SpoolmanMirror:
    """Keeps Spoolman in step with the registry."""

    def __init__(self, hass: HomeAssistant, manager: RespoolManager, url: str) -> None:
        """Initialise the mirror."""
        self.hass = hass
        self.manager = manager
        self.url = url
        self.client = SpoolmanClient(async_get_clientsession(hass), url)
        self._lock = asyncio.Lock()
        self._unsubs: list[Callable[[], None]] = []
        self._debouncer = Debouncer(
            hass, LOGGER, cooldown=10.0, immediate=False, function=self.async_sync
        )
        self.last_error: str | None = None
        self.last_success: str | None = None
        self.version: str | None = None
        self._field_ready = False

    @property
    def state(self) -> dict[str, Any]:
        """Return persisted mirror state."""
        state = self.manager.registry.spoolman_state
        state.setdefault("baselines", {})
        state.setdefault("mirrored", {})
        # ReSpool's remaining weight as last sent, per spool.
        state.setdefault("pushed", {})
        return state

    @property
    def available(self) -> bool:
        """Return True when the last sync worked."""
        return self.last_error is None and self.last_success is not None

    @callback
    def async_start(self) -> None:
        """Start periodic syncs."""
        self._unsubs.append(async_track_time_interval(self.hass, self._interval, SYNC_INTERVAL))
        self._unsubs.append(async_call_later(self.hass, 1, self._interval))
        self._unsubs.append(self.manager.registry.async_add_listener(self._registry_changed))

    @callback
    def async_stop(self) -> None:
        """Stop syncing."""
        for unsub in self._unsubs:
            unsub()
        self._unsubs.clear()
        self._debouncer.async_shutdown()

    @callback
    def _interval(self, _now: Any = None) -> None:
        self.hass.async_create_background_task(self.async_sync(), "respool_spoolman_sync")

    @callback
    def _registry_changed(self, kind: str, spool_id: str) -> None:
        self._debouncer.async_schedule_call()

    async def async_sync(self) -> None:
        """Run one sync; never raises."""
        if self._lock.locked():
            return
        async with self._lock:
            try:
                await self._sync()
            except SpoolmanError as err:
                self._failed(str(err))
            except Exception as err:  # noqa: BLE001 - a mirror bug must not break the registry
                LOGGER.exception("Spoolman sync failed")
                self._failed(f"{type(err).__name__}: {err}")
            else:
                self._succeeded()

    def _failed(self, error: str) -> None:
        if self.last_error is None:
            LOGGER.warning("Spoolman at %s is unreachable: %s", url_host(self.url), error)
        self.last_error = error
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            ISSUE_SPOOLMAN_UNREACHABLE,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_SPOOLMAN_UNREACHABLE,
            translation_placeholders={"url": url_host(self.url) or "", "error": error[:200]},
        )

    def _succeeded(self) -> None:
        if self.last_error is not None:
            LOGGER.info("Spoolman at %s is reachable again", url_host(self.url))
        self.last_error = None
        self.last_success = self.manager.now_iso()
        ir.async_delete_issue(self.hass, DOMAIN, ISSUE_SPOOLMAN_UNREACHABLE)

    # ------------------------------------------------------------------- sync

    async def _sync(self) -> None:
        if self.version is None:
            self.version = (await self.client.info()).get("version")
        if not self._field_ready:
            await self.client.ensure_extra_field()
            self._field_ready = True
        registry = self.manager.registry
        remote = {
            int(s["id"]): s
            for s in await self.client.list("spool", {"allow_archived": "true"})
            if "id" in s
        }
        by_respool = {rid: s for s in remote.values() if (rid := _extra_respool_id(s))}
        vendors: dict[str, int] | None = None
        filaments: list[dict[str, Any]] | None = None
        mirrored: dict[str, int] = self.state["mirrored"]
        baselines: dict[str, float] = self.state["baselines"]

        for spool_id in list(registry.spools):
            entry = registry.spools.get(spool_id)
            if entry is None:
                continue
            alias = (entry.record.get("aliases") or {}).get("spoolman_id")
            remote_spool = remote.get(int(alias)) if alias and str(alias).isdigit() else None
            if remote_spool is None and spool_id in by_respool:
                remote_spool = by_respool[spool_id]
                registry.set_alias(spool_id, "spoolman_id", str(remote_spool["id"]))
            elif remote_spool is None and alias:
                # Deleted in Spoolman: mirror it again.
                registry.set_alias(spool_id, "spoolman_id", None)
                baselines.pop(spool_id, None)
            if remote_spool is None:
                if vendors is None:
                    vendors = {v["name"]: int(v["id"]) for v in await self.client.list("vendor")}
                    filaments = await self.client.list("filament")
                assert filaments is not None
                filament_id = await self._ensure_filament(entry, vendors, filaments)
                payload = self._spool_payload(entry, create=True) | {"filament_id": filament_id}
                created = await self.client.create("spool", payload)
                registry.set_alias(spool_id, "spoolman_id", str(created["id"]))
                mirrored[spool_id] = int(created["id"])
                baselines[spool_id] = to_float(created.get("used_weight")) or 0.0
                if "remaining_weight" in payload:
                    self.state["pushed"][spool_id] = payload["remaining_weight"]
                continue
            mirrored[spool_id] = int(remote_spool["id"])
            await self._reconcile(entry, remote_spool, baselines)

        # Spools deleted from ReSpool: archive their mirror, keep Spoolman's history.
        for spool_id, remote_id in list(mirrored.items()):
            if spool_id in registry.spools:
                continue
            remote_spool = remote.get(remote_id)
            if remote_spool is not None and not remote_spool.get("archived"):
                await self.client.patch("spool", remote_id, {"archived": True})
            mirrored.pop(spool_id, None)
            baselines.pop(spool_id, None)
            self.state["pushed"].pop(spool_id, None)
        registry.async_schedule_save()

    async def _reconcile(
        self, entry: SpoolEntry, remote_spool: dict[str, Any], baselines: dict[str, float]
    ) -> None:
        """Read new usage from Spoolman (when asked to), then push ReSpool's figures.

        Without reading usage, Spoolman is a copy: ReSpool's remaining weight is
        sent when it changes in ReSpool, and use another program records in
        Spoolman (a print host's Spoolman plugin) is neither charged nor undone
        every minute: ReSpool's own figure replaces it at its next change.
        """
        spool_id = entry.id
        reads_usage = self.manager.spoolman_reads_usage
        used = to_float(remote_spool.get("used_weight")) or 0.0
        baseline = baselines.get(spool_id)
        if (
            reads_usage
            and baseline is not None
            and used - baseline > USE_EPSILON_G
            and not entry.archived
        ):
            self.manager.registry.consume(spool_id, used - baseline, "spoolman", entry.slot_id)
        baselines[spool_id] = used
        pushed: dict[str, float] = self.state["pushed"]
        wanted = self._spool_payload(entry, create=False)
        if entry.known_full_g is None:
            # ReSpool only guesses this reel's full weight: Spoolman's stands,
            # and so does the price worked out from it. What is left counts
            # from Spoolman's weight, unless the reel has been weighed.
            # Without a weight on the spool Spoolman refuses what is left.
            for key in ("initial_weight", "price", "remaining_weight"):
                wanted.pop(key, None)
            if initial := to_float(remote_spool.get("initial_weight")):
                left = entry.remaining_g if entry.measured else max(0.0, initial - entry.consumed_g)
                wanted["remaining_weight"] = round(min(left, initial), 2)
        changes: dict[str, Any] = {}
        for key, value in wanted.items():
            if key == "remaining_weight":
                current = to_float(remote_spool.get("remaining_weight"))
                last = pushed.get(spool_id)
                if not reads_usage and last is not None and abs(last - value) <= 0.5:
                    continue
                if current is None or abs(current - value) > 0.5:
                    changes[key] = value
                else:
                    pushed[spool_id] = value
            elif key == "extra":
                if _extra_respool_id(remote_spool) != spool_id:
                    changes[key] = value
            elif key in ("initial_weight", "spool_weight", "price"):
                current = to_float(remote_spool.get(key))
                if value is not None and (current is None or abs(current - value) > 0.01):
                    changes[key] = value
            elif remote_spool.get(key) != value:
                changes[key] = value
        if not changes:
            return
        # Send the initial weight first: Spoolman turns remaining into used
        # weight against the stored initial weight, and keeps used weight
        # (not remaining) when only the initial weight changes.
        if "initial_weight" in changes:
            changes["remaining_weight"] = wanted["remaining_weight"]
            await self.client.patch(
                "spool", int(remote_spool["id"]), {"initial_weight": changes.pop("initial_weight")}
            )
        result = await self.client.patch("spool", int(remote_spool["id"]), changes)
        if "remaining_weight" in changes:
            pushed[spool_id] = changes["remaining_weight"]
        if isinstance(result, dict):
            baselines[spool_id] = to_float(result.get("used_weight")) or 0.0

    def _spool_payload(self, entry: SpoolEntry, *, create: bool) -> dict[str, Any]:
        record = entry.record
        payload: dict[str, Any] = {
            "initial_weight": round(entry.full_g, 2),
            "remaining_weight": round(min(entry.remaining_g, entry.full_g), 2),
            "location": record.get("location") or None,
            "archived": entry.archived,
            "extra": {EXTRA_KEY: json.dumps(entry.id)},
        }
        if (empty := to_float(record.get("empty_spool_g"))) is not None:
            payload["spool_weight"] = empty
        if (price := to_float(record.get("price_per_kg"))) is not None:
            payload["price"] = round(price * entry.full_g / 1000.0, 2)
        if create:
            payload["comment"] = f"{entry.display_name} (ReSpool)"
        return payload

    async def _ensure_filament(
        self, entry: SpoolEntry, vendors: dict[str, int], filaments: list[dict[str, Any]]
    ) -> int:
        """Find or create the Spoolman filament (and vendor) for a spool."""
        record = entry.record
        brand = record.get("brand")
        vendor_id = None
        if brand:
            vendor_id = vendors.get(brand)
            if vendor_id is None:
                vendor = await self.client.create("vendor", {"name": brand[:64]})
                vendor_id = vendors[brand] = int(vendor["id"])
        material = record.get("material") or None
        name = " ".join(str(p) for p in (material, record.get("subtype")) if p) or "Filament"
        colors = [c.lstrip("#") for c in (record.get("colors_hex") or []) if c]
        color = (record.get("color_hex") or "").lstrip("#") or None
        diameter = to_float(record.get("diameter_mm")) or 1.75
        density = density_for(entry)
        for item in filaments:
            if (
                (item.get("vendor") or {}).get("id") == vendor_id
                and item.get("name") == name
                and item.get("material") == material
                and (item.get("color_hex") or "").upper() == (color or "").upper()
                and abs((to_float(item.get("diameter")) or 0) - diameter) < 0.01
            ):
                return int(item["id"])
        payload: dict[str, Any] = {
            "name": name[:64],
            "material": material,
            "vendor_id": vendor_id,
            "density": density,
            "diameter": diameter,
            "weight": entry.full_g,
        }
        if len(colors) >= 2:
            payload["multi_color_hexes"] = ",".join(colors)
            payload["multi_color_direction"] = "coaxial"
        elif color:
            payload["color_hex"] = color
        if (empty := to_float(record.get("empty_spool_g"))) is not None:
            payload["spool_weight"] = empty
        if (nozzle := to_float(record.get("nozzle_min_c"))) is not None:
            payload["settings_extruder_temp"] = int(nozzle)
        if (bed := to_float(record.get("bed_min_c"))) is not None:
            payload["settings_bed_temp"] = int(bed)
        created = await self.client.create("filament", payload)
        filaments.append(created)
        return int(created["id"])

    def diagnostics(self) -> dict[str, Any]:
        """Return mirror status for diagnostics."""
        return {
            "url": url_host(self.url),
            "version": self.version,
            "available": self.available,
            "last_error": self.last_error,
            "last_success": self.last_success,
            "mirrored": len(self.state["mirrored"]),
        }
