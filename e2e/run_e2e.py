"""End-to-end run: a real Home Assistant, ReSpool, a stand-in Anycubic ACE, and
a WebSocket client playing the ReSpool app.

    uv venv --python 3.14 /tmp/e2e-venv
    uv pip install --python /tmp/e2e-venv/bin/python homeassistant==2026.10.4
    /tmp/e2e-venv/bin/python e2e/run_e2e.py /path/to/empty/config-dir

The config dir is wiped and rebuilt. Home Assistant listens on 127.0.0.1 only.
A throwaway user with a random password is created in that config dir; the
password and tokens live only in this process and HA's own storage there.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import secrets
import shutil
import signal
import subprocess
import sys
import time
from typing import Any
import uuid

import aiohttp

REPO = Path(__file__).resolve().parent.parent
PORT = 18123
BASE = f"http://127.0.0.1:{PORT}"
CLIENT_ID = f"{BASE}/"
HASS = Path(sys.executable).with_name("hass")
SPOOL_ID = str(uuid.uuid5(uuid.NAMESPACE_URL, "respool-e2e-blue-pla"))
SKU_SPOOL_ID = str(uuid.uuid5(uuid.NAMESPACE_URL, "respool-e2e-sku-reel"))

CONFIGURATION = """\
homeassistant:
  name: ReSpool E2E
  unit_system: metric
  time_zone: UTC
  latitude: 0
  longitude: 0
  elevation: 0
http:
  server_host: 127.0.0.1
  server_port: {port}
api:
config:
anycubic_cloud:
logger:
  default: warning
  logs:
    custom_components.respool: debug
"""

transcript: list[str] = []


def log(title: str, data: Any = None) -> None:
    """Print and keep a step of the run."""
    line = f"### {title}"
    if data is not None:
        line += "\n" + json.dumps(data, indent=2, sort_keys=True, default=str)
    print(line, flush=True)
    transcript.append(line)


def prepare(config: Path) -> str:
    """Build the config dir and a throwaway user; return the password."""
    if config.exists():
        shutil.rmtree(config)
    (config / "custom_components").mkdir(parents=True)
    (config / "configuration.yaml").write_text(CONFIGURATION.format(port=PORT))
    shutil.copytree(
        REPO / "custom_components" / "respool", config / "custom_components" / "respool"
    )
    shutil.copytree(
        REPO / "e2e" / "custom_components" / "anycubic_cloud",
        config / "custom_components" / "anycubic_cloud",
    )
    password = secrets.token_urlsafe(18)
    subprocess.run(
        [str(HASS), "--script", "auth", "-c", str(config), "add", "e2e", password],
        check=True,
        capture_output=True,
    )
    return password


def start(config: Path) -> subprocess.Popen[bytes]:
    """Start Home Assistant."""
    return subprocess.Popen(
        [
            sys.executable,
            str(Path(__file__).with_name("hass_safe.py")),
            "-c",
            str(config),
            "--log-file",
            str(config / "e2e.log"),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def stop(process: subprocess.Popen[bytes]) -> None:
    """Stop Home Assistant cleanly."""
    process.send_signal(signal.SIGTERM)
    try:
        process.wait(timeout=60)
    except subprocess.TimeoutExpired:
        process.kill()


async def wait_up(session: aiohttp.ClientSession) -> None:
    """Wait until the HTTP API answers."""
    # The first start installs the frontend and other core requirements.
    deadline = time.monotonic() + 900
    while time.monotonic() < deadline:
        try:
            async with session.get(f"{BASE}/api/") as resp:
                if resp.status in (200, 401):
                    return
        except aiohttp.ClientError:
            pass
        await asyncio.sleep(0.5)
    raise RuntimeError("Home Assistant did not start")


async def login(session: aiohttp.ClientSession, password: str) -> str:
    """Log in through the normal auth flow; return an access token."""
    async with session.post(
        f"{BASE}/auth/login_flow",
        json={
            "client_id": CLIENT_ID,
            "handler": ["homeassistant", None],
            "redirect_uri": CLIENT_ID,
        },
    ) as resp:
        flow = await resp.json()
    async with session.post(
        f"{BASE}/auth/login_flow/{flow['flow_id']}",
        json={"client_id": CLIENT_ID, "username": "e2e", "password": password},
    ) as resp:
        result = await resp.json()
    async with session.post(
        f"{BASE}/auth/token",
        data={"grant_type": "authorization_code", "code": result["result"], "client_id": CLIENT_ID},
    ) as resp:
        return (await resp.json())["access_token"]


class Client:
    """A minimal Home Assistant WebSocket client."""

    def __init__(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        self.ws = ws
        self.next_id = 1
        self.results: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self.events: dict[int, asyncio.Queue[Any]] = {}
        self.reader = asyncio.create_task(self._read())

    async def _read(self) -> None:
        async for message in self.ws:
            data = json.loads(message.data)
            for item in data if isinstance(data, list) else [data]:
                if item["type"] == "result" and item["id"] in self.results:
                    self.results.pop(item["id"]).set_result(item)
                elif item["type"] == "event":
                    self.events.setdefault(item["id"], asyncio.Queue()).put_nowait(item["event"])

    async def call(self, msg_type: str, **payload: Any) -> dict[str, Any]:
        """Send a command and wait for its result."""
        msg_id = self.next_id
        self.next_id += 1
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self.results[msg_id] = future
        self.events.setdefault(msg_id, asyncio.Queue())
        await self.ws.send_json({"id": msg_id, "type": msg_type, **payload})
        result = await asyncio.wait_for(future, 30)
        result["_id"] = msg_id
        return result

    async def next_event(self, sub_id: int, wait: float = 10) -> Any:
        """Return the next event of a subscription."""
        return await asyncio.wait_for(self.events[sub_id].get(), wait)

    async def drain(self, sub_id: int, settle: float = 1.0) -> list[Any]:
        """Collect events until none arrive for `settle` seconds."""
        out = []
        while True:
            try:
                out.append(await self.next_event(sub_id, settle))
            except TimeoutError:
                return out


async def connect(session: aiohttp.ClientSession, token: str) -> Client:
    """Open and authenticate a WebSocket."""
    ws = await session.ws_connect(f"{BASE}/api/websocket")
    assert (await ws.receive_json())["type"] == "auth_required"
    await ws.send_json({"type": "auth", "access_token": token})
    assert (await ws.receive_json())["type"] == "auth_ok"
    return Client(ws)


async def keep_http_config(session: aiohttp.ClientSession, token: str) -> None:
    """Confirm the test port so Home Assistant keeps it.

    From 2026.10 the `http:` YAML moves into storage as a trial config.
    Unless it is confirmed within five minutes Home Assistant goes back to
    port 8123 and restarts, which ends any run that takes longer. Older
    versions have no such command; nothing to confirm is fine too.
    """
    client = await connect(session, token)
    try:
        await client.call("http/config/promote")
    finally:
        client.reader.cancel()
        await client.ws.close()


def summarise(delta: dict[str, Any]) -> dict[str, Any]:
    """Shorten a respool/subscribe message for the log."""
    if delta["kind"] == "spool":
        spool = delta["spool"]
        keys = ("id", "name", "measured_g", "consumed_g", "remaining_g", "running_low")
        short = {k: spool.get(k) for k in keys}
        short["slot_id"] = (spool.get("slot") or {}).get("slot_id")
        return {"kind": "spool", "spool": short}
    if delta["kind"] in ("slots", "snapshot"):
        out = {
            "kind": delta["kind"],
            "slots": [
                {k: s.get(k) for k in ("slot_id", "label", "material", "color_hex", "spool_id")}
                for s in delta["slots"]
            ],
        }
        if "spools" in delta:
            out["spools"] = len(delta["spools"])
        return out
    return delta


async def phase_one(session: aiohttp.ClientSession, token: str) -> dict[str, Any]:
    """Set up ReSpool, drive the app flow, print, run low."""
    async with session.post(
        f"{BASE}/api/config/config_entries/flow",
        json={"handler": "respool"},
        headers={"Authorization": f"Bearer {token}"},
    ) as resp:
        flow = await resp.json()
    async with session.post(
        f"{BASE}/api/config/config_entries/flow/{flow['flow_id']}",
        json={"low_threshold_pct": 15},
        headers={"Authorization": f"Bearer {token}"},
    ) as resp:
        created = await resp.json()
    log("Config flow: ReSpool entry", {"type": created["type"], "title": created["title"]})
    await asyncio.sleep(2)

    client = await connect(session, token)
    info = await client.call("respool/info")
    log("respool/info", info["result"])

    events = await client.call("subscribe_events", event_type="respool_running_low")
    consumed_events = await client.call("subscribe_events", event_type="respool_consumed")
    sub = await client.call("respool/subscribe")
    snapshot = await client.next_event(sub["_id"])
    log("respool/subscribe: first message", summarise(snapshot))

    slots = (await client.call("respool/slots"))["result"]["slots"]
    slot3 = next(s for s in slots if s["label"].endswith("Slot 3"))
    slot1 = next(s for s in slots if s["label"].endswith("Slot 1"))
    log("respool/slots: ACE slot 3 before", slot3)

    ops = [
        {
            "op_id": "e2e-op-1",
            "type": "upsert",
            "spool": {
                "id": SPOOL_ID,
                "name": "Blue PLA",
                "brand": "Anycubic",
                "material": "PLA",
                "color_hex": "#2196F3",
                "full_g": 1000,
                "empty_spool_g": 180,
                "tag_uids": ["04E2E0000000AA"],
                "tag_format": "openspool",
            },
        },
        {
            "op_id": "e2e-op-2",
            "type": "measure",
            "id": SPOOL_ID,
            "measured_g": 200,
        },
        {"op_id": "e2e-op-3", "type": "assign", "id": SPOOL_ID, "slot_id": slot3["slot_id"]},
    ]
    applied = await client.call("respool/apply", ops=ops)
    log(
        "respool/apply: upsert + measure + assign",
        [
            {k: r.get(k) for k in ("op_id", "ok", "error", "created", "write", "note")}
            for r in applied["result"]["results"]
        ],
    )
    replay = await client.call("respool/apply", ops=ops)
    log(
        "respool/apply: the same ops again (offline queue resent)",
        [{k: r.get(k) for k in ("op_id", "ok", "replayed")} for r in replay["result"]["results"]],
    )
    deltas = await client.drain(sub["_id"])
    log("respool/subscribe: deltas after apply", [summarise(d) for d in deltas])

    calls = await client.call(
        "call_service",
        domain="anycubic_cloud",
        service="fake_calls",
        return_response=True,
    )
    log("Stand-in Anycubic: actions ReSpool called", calls["result"]["response"]["calls"])

    # A reel the printer already knows: the SKU written to its tag matches.
    sku_reel = await client.call(
        "respool/apply",
        ops=[
            {
                "op_id": "e2e-op-4",
                "type": "upsert",
                "spool": {
                    "id": SKU_SPOOL_ID,
                    "name": "ACE PLA",
                    "brand": "Anycubic",
                    "material": "PLA",
                    "color_hex": "#2196F3",
                    "aliases": {"anycubic_sku": slot1["printer_key"].get("anycubic_sku")},
                },
            }
        ],
    )
    log(
        "respool/apply: reel whose tag SKU is already in ACE slot 1",
        {
            "result": sku_reel["result"]["results"][0].get("error")
            or (sku_reel["result"]["results"][0]["spool"].get("slot") or {}).get("slot_id"),
            "expected": slot1["slot_id"],
        },
    )
    await client.drain(sub["_id"])

    # A 60 g print from slot 3: filament_used goes up by 60.
    await client.call(
        "call_service",
        domain="anycubic_cloud",
        service="fake_print",
        service_data={"slot_number": 3, "grams": 60},
    )
    consumed = await client.next_event(consumed_events["_id"])
    log("Event respool_consumed", consumed["data"])
    low = await client.next_event(events["_id"])
    log("Event respool_running_low", low["data"])
    deltas = await client.drain(sub["_id"])
    log("respool/subscribe: deltas after the print", [summarise(d) for d in deltas])

    states = (await client.call("get_states"))["result"]
    todo_entity = next(s["entity_id"] for s in states if s["entity_id"].startswith("todo."))
    items = await client.call(
        "call_service",
        domain="todo",
        service="get_items",
        target={"entity_id": todo_entity},
        return_response=True,
    )
    log(f"To-do list {todo_entity}", items["result"]["response"])
    spool_states = {
        s["entity_id"]: s["state"]
        for s in states
        if s["entity_id"].startswith(
            ("sensor.blue_pla", "binary_sensor.blue_pla", "sensor.respool")
        )
    }
    log("Entity states", spool_states)
    await client.ws.close()
    return {"todo_entity": todo_entity, "ops": ops}


async def phase_two(session: aiohttp.ClientSession, token: str, ops: list[dict]) -> None:
    """After a restart: the record and the op log survived."""
    client = await connect(session, token)
    spools = (await client.call("respool/spools"))["result"]["spools"]
    spool = next(s for s in spools if s["id"] == SPOOL_ID)
    log(
        "After restart: respool/spools",
        {
            **{k: spool[k] for k in ("id", "remaining_g", "running_low")},
            "slot_id": (spool.get("slot") or {}).get("slot_id"),
        },
    )
    replay = await client.call("respool/apply", ops=ops[:1])
    log(
        "After restart: op e2e-op-1 resent",
        [{k: r.get(k) for k in ("op_id", "ok", "replayed")} for r in replay["result"]["results"]],
    )
    await client.ws.close()


async def main(config: Path) -> None:
    """Run both phases."""
    password = prepare(config)
    process = start(config)
    try:
        async with aiohttp.ClientSession() as session:
            await wait_up(session)
            token = await login(session, password)
            await keep_http_config(session, token)
            log("Home Assistant up; logged in as a throwaway user")
            result = await phase_one(session, token)
        stop(process)
        log("Home Assistant stopped; starting it again")
        process = start(config)
        async with aiohttp.ClientSession() as session:
            await wait_up(session)
            await asyncio.sleep(3)
            token = await login(session, password)
            await phase_two(session, token, result["ops"])
    finally:
        stop(process)
    errors = [
        line
        for line in (config / "e2e.log").read_text().splitlines()
        if " ERROR " in line and "respool" in line
    ]
    log("ERROR lines from ReSpool in the HA log", errors)
    (config / "transcript.md").write_text("\n\n".join(transcript) + "\n")


if __name__ == "__main__":
    asyncio.run(main(Path(sys.argv[1])))
