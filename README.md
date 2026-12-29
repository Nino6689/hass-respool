# ReSpool for Home Assistant

ReSpool keeps one record per filament reel in Home Assistant. The reel gets a
stable spool ID, usually from the NFC tag the ReSpool phone app
([App Store](https://apps.apple.com/app/id6797200396),
[Google Play](https://play.google.com/store/apps/details?id=com.nino6689.spooltags))
writes or reads. ReSpool then follows that reel across your printers: which
slot it sits in, how much it has used, and how much is left.

It reads the slot and usage data that your printer integrations already
expose, and it talks to the ReSpool phone app over Home Assistant's WebSocket
API. It doesn't talk to any printer directly, except to ask OctoPrint how much
filament a print uses, with an API key you give it for that. Where the printer
integration offers a write action, ReSpool can also set a slot's material and
colour when you load a reel from the app.

## What you get

- **One device per spool**, named after the spool, with these entities:
  - remaining weight in grams
  - remaining percent
  - the slot it's in
  - its storage location
  - a *running low* problem sensor
- **A ReSpool device** with the number of spools, how many are running low,
  and the total grams on hand.
- **A "Filament to buy" to-do list.** A spool is added when it drops below the
  running-low threshold. It is removed when the spool is archived or
  restocked. Items you add yourself are kept.
- **Events** you can automate on:
  - `respool_running_low`: `id`, `name`, `remaining_g`, `remaining_pct`
  - `respool_empty`: `id`, `name`
  - `respool_consumed`: `id`, `grams`, `source`, `slot_id`
  - `respool_unassigned`: `slot_id`, `grams`, `source`, `left_id` (usage
    charged to no spool, see [Printer support](#printer-support))
- **Actions**:
  - `respool.upsert_spool`, `respool.record_weight`
  - `respool.assign_to_slot`, `respool.unassign`
  - `respool.consume`, `respool.archive_spool`, `respool.delete_spool`
  - `respool.add_manual_slot`, `respool.remove_manual_slot`
  - `respool.get_spools` and `respool.get_slots`, which return data
- **WebSocket commands** for the app: `respool/info`, `respool/spools`,
  `respool/slots`, `respool/apply` and `respool/subscribe`. The full contract
  is in [docs/CONTRACT.md](docs/CONTRACT.md). None of them needs an admin
  user.
- **A slot contract for printer integrations**:
  [docs/SLOT_CONTRACT.md](docs/SLOT_CONTRACT.md) describes a few attributes
  any integration can add so ReSpool reads its slots with no adapter for the
  brand.
- **No Spoolman needed.** ReSpool counts usage itself for every printer it
  supports. If you also use Spoolman, ReSpool can keep a copy of your spools
  there.

When you delete a spool, its device and entities are removed too.

## Printer support

ReSpool reads other integrations through Home Assistant's entity and device
registries. It keys everything by registry IDs, so renaming entities doesn't
break it. Printers with more than one unit (two ACEs, several AMS units) are
supported. When ReSpool can't tell which reel was used, it charges nothing
rather than guess.

### Swapping a reel during a print

Each reel is charged what it fed. The split is made at the moment ReSpool
learns of the swap: when the printer reports the slot empty or another tag in
it, or else when you assign the new reel. So assign it when you put it in.
Correcting a wrong assignment during a print splits that print too.

- **Klipper, OctoPrint, Creality, custom slots and the slot contract** count
  up during the print; the old reel gets what was counted until then.
- **Anycubic, Bambu Lab and Elegoo** give one figure per slot when the print
  ends. ReSpool divides it by how far the print had got while that slot was
  feeding: by extruded length on Anycubic, by percent done on Bambu Lab and
  Elegoo. Percent done is not filament used, so there the split is an
  estimate. The total is always the printer's own.

What was used out of sight is charged to neither reel. If a reel is swapped
while the printer is offline, that is what was printed until it is back, and
what it reports in the first two minutes after that. The same goes for the
whole print if nothing shows how far it had got. A notice under **Settings →
Repairs** gives the grams. Weigh the reel, or add them with `respool.consume`.

### What each printer offers

Support levels (the app shows each adapter's level, from `support` in
`respool/info`):

- **verified** (`verified`): checked against data from a real installation.
- **from upstream source** (`source`): built from the integration's published
  source at the commit given, or from a published spec. Tested against
  fixtures in that shape, but not on a printer.
- **manual** (`manual`): you pick the entities or supply the figures.
- **unverified on hardware**: the action is called as documented upstream, but
  nobody has seen it work on a printer yet.

**Active spools.** A printer that reports how much filament each print used,
but has no reel reader (Klipper, or a custom slot without a material entity),
gets one *active spool* slot (`"kind": "active"`). ReSpool can't see which
reel is loaded, so you assign it in the app or with `respool.assign_to_slot`;
it stays assigned until you change it, and each finished or stopped print is
charged to it. Change it during a print and the print is split.

| Printer integration | Slots | Usage | Writes to the printer |
| --- | --- | --- | --- |
| Anycubic Cloud & LAN (`anycubic_cloud`), ACE Pro, up to two units | verified | verified, from `…_filament_used`; falls back to drops in `…_filament_remaining` | sets the slot's material and colour, and the reel's start weight if the spool's full weight is known: unverified on hardware |
| Bambu Lab (`bambu_lab`, greghesp/ha-bambulab v3.0.1), AMS and AMS HT units, external spool | from upstream source | from upstream source: grams per tray from `print_weight` at the end of a print (scaled by progress for failed prints); falls back to drops in `remain` | `bambu_lab.set_filament`, only with Developer Mode (LAN) on: unverified on hardware |
| Creality (`ha_creality_ws` v0.9.10), CFS and external spool | from upstream source | from upstream source: length used × active slot; falls back to drops in percent | `set_cfs_material`: unverified on hardware, refused while printing |
| Elegoo (`elegoo_printer`), Canvas or single spool | from upstream source | from upstream source: grams per tool at the end of a print | none: the integration has no write action |
| PrusaLink (core) | from upstream source: one slot per printer showing the loaded material | **none**: core PrusaLink exposes no filament weight or length | none |
| Moonraker / Klipper (`moonraker`, marcolivierarsenault/moonraker-home-assistant 1.15.1, `e20ac3a1`) | from upstream source: one active spool per printer | from upstream source: each print's `filament_used` (metres) when it completes, is cancelled or fails, turned into grams with the spool's diameter and density | none |
| OctoPrint (core `octoprint`, Home Assistant 2026.12.2) | from upstream source: one active spool per printer | from upstream source: OctoPrint's filament estimate for the file (`/api/job`) times the share printed, charged when the print ends. Needs [a connection of its own](#connecting-octoprint) | none |
| ReSpool slot contract (any integration following [docs/SLOT_CONTRACT.md](docs/SLOT_CONTRACT.md)) | from the spec: a slot per marked sensor, recognised by `tag_uid` or `sku` | from the spec: increases of the slot's cumulative grams | none |
| Custom slots (any printer, entities you pick) | manual: a slot, or an active spool without a material entity | manual: increases of your filament-used entity (mass or length, cumulative or per print) | n/a |
| Manual slots | yes | from scale readings and `respool.consume` | n/a |

Upstream gaps worth knowing about:

- **PrusaLink.** Core exposes only the material name of the selected tool,
  so ReSpool can't measure usage on a Prusa. Weigh the reel, or call
  `respool.consume`.
- **Bambu Lab.**
  - Only Bambu RFID reels have a `tray_uuid`. Other reels have to be
    assigned from the app.
  - `remain` is only meaningful when the printer's remaining-filament
    estimate is on.
  - Bambu only accepts writes in Developer Mode. Without it, the slot shows
    why ReSpool can't write.
- **Creality.** `spool_key` and `rfid` identify a material, not a reel, so
  they are never used to recognise a spool.
- **Elegoo.** Grams are reported per G-code tool, not per Canvas tray.
  ReSpool only maps tools to trays when the trays seen feeding during the
  print line up with the tools. Otherwise it charges nothing and logs why.
- **Moonraker / Klipper.**
  - Klipper reports filament used per print, as a length, for the whole
    printer: not per extruder or per slot. ReSpool charges it to the active
    spool. QIDI Box and Snapmaker U1 slot sensors are not read yet.
  - The figure is charged when the print ends. If Home Assistant is down
    when one print ends and the next starts, the end of the first print is
    lost.
  - ReSpool counts each print itself, even when Moonraker also reports it to
    Spoolman. Only with **Read usage from Spoolman** on, and the spool you
    assigned being the one Moonraker reports, does ReSpool take the usage
    from Spoolman instead, so it is not counted twice.
- **OctoPrint.**
  - Home Assistant's OctoPrint integration has no filament sensor, so ReSpool
    reads one thing from OctoPrint itself, with
    [an address and API key you give it](#connecting-octoprint): `GET
    /api/job`, about every 30 seconds during a print and once when it ends. It
    never sends OctoPrint a command.
  - The figure is an estimate: the slicer's filament length for the file
    (from OctoPrint's G-code analysis) times the share of the file printed.
    A cancelled print is charged up to where it stopped.
  - Prints from the printer's SD card have no analysis, so nothing is charged
    for them. Weigh the reel, or call `respool.consume`.
  - A printer with several tools has one active spool, charged the total of
    all tools.
- **Slot contract and custom slots.** An entity another adapter already
  reads stays with that adapter, so no slot or gram is counted twice.

Each adapter's source file cites the upstream file and commit it was built
from.

**Tried an adapter on a real printer?** Please send a field report: ReSpool's
diagnostics from before and after a print, and what the printer says it used.
[docs/FIELD_REPORTS.md](docs/FIELD_REPORTS.md) says exactly what to send, and
how each report becomes a test that replays it.

## Install

ReSpool needs Home Assistant 2026.10 or newer.

1. In HACS, open the menu, choose **Custom repositories** and add
   `https://github.com/Nino6689/hass-respool` as an **Integration**.
2. Install **ReSpool** and restart Home Assistant.
3. Go to **Settings → Devices & services → Add integration → ReSpool**.

There is only one ReSpool entry per Home Assistant.

## Options

- **Running-low threshold (%)**: a spool counts as running low below this
  share of its full weight. Default 15 %.
- **Spoolman URL**: optional, for example `http://192.168.1.20:7912`. It is
  checked with `GET /api/v1/info` before it is saved.
- **Read usage from Spoolman**: off for new installs. See [Spoolman](#spoolman).
- **Write to printers**: on by default. When off, ReSpool never calls a
  printer integration's action.
- **Adapters**: turn each printer integration on or off, as well as the
  slot contract, custom slots and manual slots.

## Custom slots

For a printer no adapter covers, describe its slot with entities it already
has: **Settings → Devices & services → ReSpool → Add custom slot**. Give it a
name and, all optional:

- **Material** and/or **Reel loaded**: with either, it is a slot that reports
  its reel, and the spool is taken out when the slot reports none. Without
  both, it is an active spool.
- **Colour** (`#RRGGBB` state or `color_hex` attribute) and **Filament left**
  (percent or grams).
- **Filament used**: a mass (g, kg) or length (mm, cm, m) entity, either a
  running total or a figure that starts from zero with each print. ReSpool
  charges its increases, never a decrease, and skips unavailable states.
- **Printing**: on (or printing, running, paused) during a print. With it,
  each print is charged once when it ends.

Edit or delete a custom slot from the same page. Entities are kept by
registry id, so renaming them doesn't break the slot.

## Connecting OctoPrint

ReSpool follows an OctoPrint printer through Home Assistant's OctoPrint
integration, so set that up first. To count filament it also needs an address
and API key of its own; it never uses the ones you gave that integration.

1. In OctoPrint, open your user's settings → **Application Keys** and make a
   key for ReSpool.
2. In Home Assistant, go to **Settings → Devices & services → ReSpool → Add
   OctoPrint connection**. Pick the printer, then enter OctoPrint's address
   and the key. ReSpool checks them before it saves.

Without a connection the printer still has its active spool, but its prints
are not charged. A notice under **Settings → Repairs** says so once you assign
a spool. You don't need a connection if ReSpool reads usage from Spoolman.

**Updating from 0.2.x:** those versions used the OctoPrint integration's key.
Add a connection once for each OctoPrint printer.

## Using it with the app

Get the ReSpool app from the
[App Store](https://apps.apple.com/app/id6797200396) (iPhone) or
[Google Play](https://play.google.com/store/apps/details?id=com.nino6689.spooltags)
(Android).

1. In the ReSpool app, connect to your Home Assistant.
2. Scan a reel. The app sends the spool to Home Assistant with
   `respool/apply`. Changes made offline are sent later and applied once:
   ReSpool remembers the last 2,000 operation IDs.
3. Load the reel into a slot in the app, or let ReSpool recognise it. For
   Anycubic, Bambu and slot-contract printers, ReSpool recognises a known tag
   in a slot by itself. An active spool is always assigned by you.
4. Print. Usage reported by the printer integration is charged to the spool
   in that slot. Weighing the reel in the app resets the remaining weight.

## Spoolman

ReSpool doesn't need Spoolman: it counts usage itself for every printer it
supports, including Moonraker / Klipper and OctoPrint. Spoolman is an
optional copy, for tools that read it.

With a Spoolman URL set, ReSpool:

- creates a vendor, filament and spool in Spoolman for each ReSpool spool;
- stores the Spoolman spool ID as the alias `spoolman_id`;
- stores the ReSpool ID in the Spoolman extra field `respool_id`, which
  ReSpool registers itself;
- pushes weight, location, price and archive changes. When ReSpool's
  remaining weight changes, it replaces Spoolman's. A spool whose full weight
  ReSpool doesn't know keeps the initial weight and price set in Spoolman; if
  Spoolman has no initial weight for it either, what is left isn't sent.

**Read usage from Spoolman** (an option, off for new installs) also charges
increases in Spoolman's `used_weight` that another program recorded, such as
a Moonraker or OctoPrint Spoolman plugin. With it on, ReSpool leaves those
printers' prints to Spoolman so nothing is counted twice: Moonraker's when
Moonraker reports the assigned spool, OctoPrint's whenever the assigned
spool is in Spoolman. Installs from before 0.2.0 keep it on until you turn it
off. To stop depending on Spoolman, turn it off: ReSpool then counts those
prints itself.

With it off, use a print host's Spoolman plugin records mid-print shows in
Spoolman until the print ends; then ReSpool's own figure replaces it.

When you delete a spool in ReSpool, its Spoolman spool is archived, not
deleted. If Spoolman can't be reached, a repair issue appears, and ReSpool
retries every minute.

## Notifications blueprint

`blueprints/automation/respool/running_low_notify.yaml` sends a companion app
notification when a spool runs low, and optionally when it is empty. Import it
from **Settings → Automations & scenes → Blueprints → Import blueprint** with
this URL:

```
https://github.com/Nino6689/hass-respool/blob/main/blueprints/automation/respool/running_low_notify.yaml
```

## Privacy

- **Tag UIDs** are stored in Home Assistant's `.storage`. They are left out of
  diagnostics.
- **The Spoolman URL** keeps only its host in diagnostics. It never includes
  a user name or password in `respool/info`.
- **OctoPrint's address and API key** are kept in ReSpool's own settings in
  Home Assistant. They are not logged or put in diagnostics, and ReSpool never
  reads another integration's credentials.
- **Diagnostics** hold only the printer entities ReSpool reads, and their
  devices: nothing else those integrations offer, such as account figures. The
  names you gave your devices are left out, though an entity id can still
  contain one.

## Development

```bash
uv venv --python 3.14
uv pip install -r requirements_test.txt
uv run --no-project pytest --cov
uv run --no-project ruff check . && uv run --no-project ruff format --check .
```

[docs/E2E.md](docs/E2E.md) records an end-to-end run against a real Home
Assistant.

## Licence

MIT. See [LICENSE](LICENSE).

ReSpool doesn't contain code from any of the printer integrations it reads.
Some of them are GPL, so ReSpool only uses their public interface: entity
keys, attributes and action schemas.
