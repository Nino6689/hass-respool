"""Spoolman mirror: create, adopt, read usage, push changes, survive outages."""

from __future__ import annotations

import json
from typing import Any

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.aiohttp_client import async_get_clientsession
import pytest
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.respool.const import DOMAIN, ISSUE_SPOOLMAN_UNREACHABLE
from custom_components.respool.spoolman import (
    NotSpoolman,
    SpoolmanClient,
    SpoolmanError,
    normalise_url,
    url_host,
    url_without_credentials,
)

from .helpers import SPOOL_ID, SPOOL_ID_2, setup_respool, spool_record

URL = "http://spoolman.local:7912"


class FakeSpoolman:
    """An in-memory Spoolman with the behaviour the mirror relies on (v0.27.1)."""

    def __init__(self) -> None:
        self.down = False
        self.fields: list[dict[str, Any]] = []
        self.vendors: dict[int, dict[str, Any]] = {}
        self.filaments: dict[int, dict[str, Any]] = {}
        self.spools: dict[int, dict[str, Any]] = {}
        self.calls: list[tuple[str, str, Any]] = []
        self._next = 1

    def _id(self) -> int:
        self._next += 1
        return self._next

    def _spool_out(self, spool: dict[str, Any]) -> dict[str, Any]:
        out = dict(spool)
        out["filament"] = self.filaments[spool["filament_id"]]
        if spool.get("initial_weight") is not None:
            out["remaining_weight"] = max(0.0, spool["initial_weight"] - spool["used_weight"])
        return out

    async def request(
        self,
        method: str,
        path: str,
        *,
        payload: Any = None,
        params: dict[str, str] | None = None,
    ) -> Any:
        if self.down:
            raise SpoolmanError("ClientConnectorError: connection refused")
        self.calls.append((method, path, payload))
        parts = path.strip("/").split("/")
        if path == "/info":
            return {"version": "0.27.1", "debug_mode": False}
        if parts[0] == "field":
            if method == "GET":
                return self.fields
            self.fields.append({"key": parts[2], **payload})
            return self.fields
        if parts[0] == "vendor":
            if method == "GET":
                return list(self.vendors.values())
            vendor = {"id": self._id(), **payload}
            self.vendors[vendor["id"]] = vendor
            return vendor
        if parts[0] == "filament":
            if method == "GET":
                return list(self.filaments.values())
            for required in ("density", "diameter"):
                if required not in payload:
                    raise SpoolmanError(f"HTTP 422: {required} missing", 422)
            assert "#" not in (payload.get("color_hex") or "")
            filament = {"id": self._id(), **payload}
            filament["vendor"] = self.vendors.get(payload.get("vendor_id"))
            self.filaments[filament["id"]] = filament
            return filament
        if parts[0] == "spool":
            if method == "GET":
                return [self._spool_out(s) for s in self.spools.values()]
            if method == "POST":
                spool = {"id": self._id(), "used_weight": 0.0, "archived": False, **payload}
                if "remaining_weight" in payload:
                    spool["used_weight"] = payload["initial_weight"] - spool.pop("remaining_weight")
                self.spools[spool["id"]] = spool
                return self._spool_out(spool)
            spool_id = int(parts[1])
            if spool_id not in self.spools:
                raise SpoolmanError("HTTP 404: Item not found", 404)
            spool = self.spools[spool_id]
            changes = dict(payload)
            if "remaining_weight" in changes:
                if spool["initial_weight"] is None:
                    raise SpoolmanError("HTTP 400: initial_weight is not set", 400)
                spool["used_weight"] = spool["initial_weight"] - changes.pop("remaining_weight")
            spool.update(changes)
            return self._spool_out(spool)
        raise AssertionError(f"unexpected {method} {path}")


@pytest.fixture
def spoolman(monkeypatch: pytest.MonkeyPatch) -> FakeSpoolman:
    """Route the client to an in-memory Spoolman."""
    fake = FakeSpoolman()

    async def request(self: SpoolmanClient, method: str, path: str, **kwargs: Any) -> Any:
        return await fake.request(method, path, **kwargs)

    monkeypatch.setattr(SpoolmanClient, "request", request)
    return fake


def manager(hass: HomeAssistant):
    return hass.config_entries.async_loaded_entries(DOMAIN)[0].runtime_data


async def apply(hass: HomeAssistant, *ops: dict) -> list[dict]:
    results = await manager(hass).async_apply(list(ops), remember=False)
    await hass.async_block_till_done()
    return results


async def sync(hass: HomeAssistant) -> None:
    await manager(hass).spoolman.async_sync()
    await hass.async_block_till_done()


def alias(hass: HomeAssistant, spool_id: str = SPOOL_ID) -> str | None:
    return manager(hass).registry.spools[spool_id].record["aliases"].get("spoolman_id")


async def test_mirror_creates_and_is_idempotent(
    hass: HomeAssistant, spoolman: FakeSpoolman
) -> None:
    await setup_respool(hass, {"spoolman_url": URL})
    await apply(
        hass,
        {"type": "upsert", "spool": spool_record(price_per_kg=20, location="Shelf A")},
        {"type": "upsert", "spool": spool_record(id=SPOOL_ID_2, tag_uids=["04FFEEDDCCBBAA"])},
    )
    await sync(hass)

    assert spoolman.fields == [{"key": "respool_id", "name": "ReSpool ID", "field_type": "text"}]
    assert [v["name"] for v in spoolman.vendors.values()] == ["Anycubic"]
    # Same material, colour and diameter: one filament for both reels.
    assert len(spoolman.filaments) == 1
    filament = next(iter(spoolman.filaments.values()))
    assert filament["color_hex"] == "2196F3"
    assert filament["density"] == 1.24
    assert filament["diameter"] == 1.75
    assert len(spoolman.spools) == 2
    remote = spoolman.spools[int(alias(hass))]
    assert json.loads(remote["extra"]["respool_id"]) == SPOOL_ID
    assert remote["initial_weight"] == 1000
    assert remote["used_weight"] == 0
    assert remote["spool_weight"] == 180
    assert remote["price"] == 20.0
    assert remote["location"] == "Shelf A"
    assert remote["comment"] == "Blue PLA (ReSpool)"

    count = len(spoolman.calls)
    await sync(hass)
    # Nothing changed: only reads.
    assert all(method == "GET" for method, _, _ in spoolman.calls[count:])
    assert manager(hass).spoolman.available
    assert manager(hass).diagnostics()["spoolman"]["mirrored"] == 2


async def test_mirror_reads_usage_and_pushes_measurements(
    hass: HomeAssistant, spoolman: FakeSpoolman
) -> None:
    await setup_respool(hass, {"spoolman_url": URL, "spoolman_read_usage": True})
    await apply(hass, {"type": "upsert", "spool": spool_record()})
    await sync(hass)
    remote_id = int(alias(hass))

    # Another tool (OctoPrint, Moonraker) reports 25 g used in Spoolman.
    spoolman.spools[remote_id]["used_weight"] = 25.0
    await sync(hass)
    entry = manager(hass).registry.spools[SPOOL_ID]
    assert entry.consumed_g == 25.0
    assert entry.usage[-1]["source"] == "spoolman"
    # Read once only.
    await sync(hass)
    assert entry.consumed_g == 25.0

    # A weighing in ReSpool is pushed as remaining weight.
    await apply(hass, {"type": "measure", "id": SPOOL_ID, "measured_g": 600})
    await sync(hass)
    assert spoolman.spools[remote_id]["used_weight"] == 400.0
    # ...and the resulting used_weight jump is not read back as usage.
    await sync(hass)
    assert manager(hass).registry.spools[SPOOL_ID].remaining_g == 600.0

    # A bigger reel: initial weight goes first so remaining maths stays right.
    await apply(hass, {"type": "upsert", "spool": {"id": SPOOL_ID, "full_g": 2000}})
    await sync(hass)
    patches = [p for m, path, p in spoolman.calls if m == "PATCH"]
    assert patches[-2] == {"initial_weight": 2000}
    assert spoolman.spools[remote_id]["initial_weight"] == 2000


async def test_copy_only_by_default(hass: HomeAssistant, spoolman: FakeSpoolman) -> None:
    """Without reading usage, Spoolman is a copy of ReSpool's figures."""
    await setup_respool(hass, {"spoolman_url": URL})
    assert manager(hass).spoolman_reads_usage is False
    await apply(hass, {"type": "upsert", "spool": spool_record()})
    await sync(hass)
    remote_id = int(alias(hass))

    # A print host's Spoolman plugin records 25 g mid-print: not charged here,
    # and not undone every minute either.
    spoolman.spools[remote_id]["used_weight"] = 25.0
    count = len(spoolman.calls)
    await sync(hass)
    await sync(hass)
    entry = manager(hass).registry.spools[SPOOL_ID]
    assert entry.consumed_g == 0
    assert not [c for c in spoolman.calls[count:] if c[0] == "PATCH"]
    assert spoolman.spools[remote_id]["used_weight"] == 25.0

    # ReSpool's own count (the print, charged when it ends) replaces it.
    await apply(hass, {"type": "consume", "id": SPOOL_ID, "grams": 30})
    await sync(hass)
    assert spoolman.spools[remote_id]["used_weight"] == 30.0
    await sync(hass)
    assert manager(hass).registry.spools[SPOOL_ID].consumed_g == 30.0

    # A weighing is pushed too.
    await apply(hass, {"type": "measure", "id": SPOOL_ID, "measured_g": 600})
    await sync(hass)
    assert spoolman.spools[remote_id]["used_weight"] == 400.0


async def test_entries_from_before_the_option_keep_reading(hass: HomeAssistant) -> None:
    from custom_components.respool.const import spoolman_reads_usage

    assert spoolman_reads_usage({"spoolman_url": URL}) is True
    assert spoolman_reads_usage({"spoolman_url": URL, "spoolman_read_usage": False}) is False
    assert spoolman_reads_usage({"spoolman_url": None, "spoolman_read_usage": True}) is False
    assert spoolman_reads_usage({}) is False


async def test_mirror_adopts_and_recreates(hass: HomeAssistant, spoolman: FakeSpoolman) -> None:
    # A spool already in Spoolman carrying our id (an earlier install).
    vendor = await spoolman.request("POST", "/vendor", payload={"name": "Anycubic"})
    filament = await spoolman.request(
        "POST",
        "/filament",
        payload={"name": "PLA", "vendor_id": vendor["id"], "density": 1.24, "diameter": 1.75},
    )
    existing = await spoolman.request(
        "POST",
        "/spool",
        payload={
            "filament_id": filament["id"],
            "initial_weight": 1000,
            "extra": {"respool_id": json.dumps(SPOOL_ID)},
        },
    )
    spoolman.spools[existing["id"]]["used_weight"] = 100.0
    await setup_respool(hass, {"spoolman_url": URL})
    await apply(hass, {"type": "upsert", "spool": spool_record(aliases={})})
    await sync(hass)
    assert alias(hass) == str(existing["id"])
    assert len(spoolman.spools) == 1
    # Adoption sets the baseline; history before it is not charged.
    assert manager(hass).registry.spools[SPOOL_ID].consumed_g == 0

    # Deleted in Spoolman: mirrored again as a new spool.
    del spoolman.spools[existing["id"]]
    await sync(hass)
    await sync(hass)
    assert alias(hass) not in (None, str(existing["id"]))
    assert len(spoolman.spools) == 1


@pytest.mark.parametrize("reads_usage", [False, True])
async def test_guessed_full_weight_leaves_spoolmans_alone(
    hass: HomeAssistant, spoolman: FakeSpoolman, reads_usage: bool
) -> None:
    """Without a full weight in the record, the one set in Spoolman stands."""
    spoolman.filaments[5] = {"id": 5, "name": "PLA", "density": 1.24, "diameter": 1.75}
    spoolman.spools[6] = {
        "id": 6,
        "filament_id": 5,
        "initial_weight": 750,
        "used_weight": 0.0,
        "price": 15.0,
        "archived": False,
        "extra": {"respool_id": json.dumps(SPOOL_ID)},
    }
    await setup_respool(hass, {"spoolman_url": URL, "spoolman_read_usage": reads_usage})
    record = spool_record(price_per_kg=20)
    del record["full_g"]
    await apply(hass, {"type": "upsert", "spool": record})
    await sync(hass)
    remote = spoolman.spools[6]
    assert alias(hass) == "6"
    assert (remote["initial_weight"], remote["used_weight"], remote["price"]) == (750, 0, 15.0)

    # Usage still reaches Spoolman, counted from its own full weight.
    await apply(hass, {"type": "consume", "id": SPOOL_ID, "grams": 100})
    await sync(hass)
    assert (remote["initial_weight"], remote["used_weight"]) == (750, 100)

    # A scale reading is a real figure, and so is a full weight once it is given.
    await apply(hass, {"type": "measure", "id": SPOOL_ID, "measured_g": 500})
    await sync(hass)
    assert (remote["initial_weight"], remote["used_weight"]) == (750, 250)
    await apply(hass, {"type": "upsert", "spool": {"id": SPOOL_ID, "full_g": 800}})
    await sync(hass)
    assert (remote["initial_weight"], remote["used_weight"], remote["price"]) == (800, 300, 16.0)


async def test_guess_is_not_sent_when_spoolman_has_no_weight(
    hass: HomeAssistant, spoolman: FakeSpoolman
) -> None:
    """Spoolman then goes by the filament's weight, which a guess would override."""
    spoolman.filaments[5] = {
        "id": 5,
        "name": "PLA",
        "density": 1.24,
        "diameter": 1.75,
        "weight": 750,
    }
    spoolman.spools[6] = {
        "id": 6,
        "filament_id": 5,
        "initial_weight": None,
        "used_weight": 0.0,
        "price": 15.0,
        "archived": False,
        "extra": {"respool_id": json.dumps(SPOOL_ID)},
    }
    await setup_respool(hass, {"spoolman_url": URL})
    record = spool_record(price_per_kg=20, location="Shelf A")
    del record["full_g"]
    await apply(
        hass,
        {"type": "upsert", "spool": record},
        {"type": "consume", "id": SPOOL_ID, "grams": 100},
    )
    await sync(hass)
    remote = spoolman.spools[6]
    assert (remote["initial_weight"], remote["price"]) == (None, 15.0)
    assert remote["location"] == "Shelf A"
    assert manager(hass).spoolman.last_error is None
    # With a full weight in the record, everything goes.
    await apply(hass, {"type": "upsert", "spool": {"id": SPOOL_ID, "full_g": 750}})
    await sync(hass)
    assert (remote["initial_weight"], remote["used_weight"], remote["price"]) == (750, 100, 15.0)


async def test_mirror_archives_deleted_spools(hass: HomeAssistant, spoolman: FakeSpoolman) -> None:
    await setup_respool(hass, {"spoolman_url": URL})
    await apply(
        hass,
        {
            "type": "upsert",
            "spool": spool_record(brand=None, color_hex=None, colors_hex=["#FF0000", "#00FF00"]),
        },
    )
    await sync(hass)
    remote_id = int(alias(hass))
    filament = next(iter(spoolman.filaments.values()))
    assert filament["multi_color_hexes"] == "FF0000,00FF00"
    assert filament["vendor"] is None

    await apply(hass, {"type": "archive", "id": SPOOL_ID})
    await sync(hass)
    assert spoolman.spools[remote_id]["archived"] is True

    await apply(hass, {"type": "delete", "id": SPOOL_ID})
    spoolman.spools[remote_id]["archived"] = False
    await sync(hass)
    # Spoolman keeps the history; the mirror is archived, not deleted.
    assert spoolman.spools[remote_id]["archived"] is True
    assert manager(hass).diagnostics()["spoolman"]["mirrored"] == 0


async def test_unreachable_raises_repair_and_recovers(
    hass: HomeAssistant, spoolman: FakeSpoolman
) -> None:
    await setup_respool(hass, {"spoolman_url": "http://user:secret@spoolman.local:7912/"})
    info = manager(hass).info()["spoolman"]
    assert info == {"enabled": True, "read_usage": False, "url": "http://spoolman.local:7912/"}
    spoolman.down = True
    await sync(hass)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_SPOOLMAN_UNREACHABLE)
    assert issue is not None
    assert issue.translation_placeholders["url"] == "http://spoolman.local:7912"
    assert "secret" not in str(issue.translation_placeholders)
    assert not manager(hass).spoolman.available
    # Still down: one issue, no crash.
    await sync(hass)

    spoolman.down = False
    await sync(hass)
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_SPOOLMAN_UNREACHABLE) is None
    assert manager(hass).spoolman.available


async def test_mirror_bug_does_not_break_registry(
    hass: HomeAssistant, spoolman: FakeSpoolman, monkeypatch: pytest.MonkeyPatch
) -> None:
    await setup_respool(hass, {"spoolman_url": URL})

    async def broken() -> None:
        raise KeyError("id")

    monkeypatch.setattr(manager(hass).spoolman, "_sync", broken)
    await sync(hass)
    assert manager(hass).spoolman.last_error == "KeyError: 'id'"
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_SPOOLMAN_UNREACHABLE)


async def test_registry_changes_schedule_a_sync(
    hass: HomeAssistant, spoolman: FakeSpoolman, freezer
) -> None:
    from datetime import timedelta

    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    await setup_respool(hass, {"spoolman_url": URL})
    freezer.tick(timedelta(seconds=2))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert ("GET", "/info", None) in spoolman.calls
    await apply(hass, {"type": "upsert", "spool": spool_record()})
    freezer.tick(timedelta(seconds=11))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert alias(hass) is not None


# ------------------------------------------------------------- the HTTP client


async def test_client_http(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    client = SpoolmanClient(async_get_clientsession(hass), URL)
    aioclient_mock.get(f"{URL}/api/v1/info", json={"version": "0.27.1"})
    assert (await client.info())["version"] == "0.27.1"

    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{URL}/api/v1/info", json={"status": "ok"})
    with pytest.raises(NotSpoolman):
        await client.info()

    aioclient_mock.clear_requests()
    aioclient_mock.get(f"{URL}/api/v1/info", text="<html>router</html>")
    with pytest.raises(NotSpoolman):
        await client.info()

    aioclient_mock.post(f"{URL}/api/v1/spool", status=422, json={"detail": "filament_id missing"})
    with pytest.raises(SpoolmanError, match="filament_id missing") as err:
        await client.create("spool", {})
    assert err.value.status == 422

    aioclient_mock.patch(f"{URL}/api/v1/spool/9", status=404, json={"message": "Item not found"})
    with pytest.raises(SpoolmanError, match="Item not found"):
        await client.patch("spool", 9, {})

    aioclient_mock.get(f"{URL}/api/v1/vendor", status=500, text="boom")
    with pytest.raises(SpoolmanError, match="boom"):
        await client.list("vendor")

    aioclient_mock.get(f"{URL}/api/v1/filament", exc=aiohttp.ClientConnectionError("refused"))
    with pytest.raises(SpoolmanError, match="refused"):
        await client.list("filament")

    aioclient_mock.get(f"{URL}/api/v1/spool", text="")
    assert await client.list("spool") == []

    aioclient_mock.get(f"{URL}/api/v1/field/spool", json=[{"key": "respool_id"}])
    await client.ensure_extra_field()


def test_url_helpers() -> None:
    assert normalise_url(" http://host:7912/ ") == "http://host:7912"
    with pytest.raises(ValueError, match="invalid_url"):
        normalise_url("ftp://host")
    with pytest.raises(ValueError, match="invalid_url"):
        normalise_url("spoolman")
    assert url_host("https://u:p@host:7912/x?y=1") == "https://host:7912"
    assert url_host(None) is None
    assert url_without_credentials("https://u:p@host/spoolman") == "https://host/spoolman"
    assert url_without_credentials(None) is None
