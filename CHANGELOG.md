# Changelog

## 0.3.1 – 2026-12-29

- OctoPrint: the API key only goes to the address you entered. ReSpool no
  longer follows a redirect to another one, and asks for the key again when
  you change the connection to a different server.
- OctoPrint: the notice about a missing connection also shows with **Read
  usage from Spoolman** on, while the assigned spool isn't in Spoolman. An
  answer ReSpool can't read no longer leaves a print open, and one printer
  can't get two connections.
- Fixed (Spoolman): a guessed full weight was still sent when the Spoolman
  spool had no initial weight, overriding the filament's.
- Diagnostics include the helpers (such as `input_number`) a custom slot reads.

## 0.3.0 – 2026-12-29

- **OctoPrint needs a connection of its own.** ReSpool no longer uses the
  address and API key you gave Home Assistant's OctoPrint integration. Add
  them once per printer under **Settings → Devices & services → ReSpool → Add
  OctoPrint connection**. Until then its prints are not charged, and a notice
  under **Settings → Repairs** says so. A notice also appears when OctoPrint
  refuses the key.
- Diagnostics hold only the entities ReSpool reads and their devices. Before,
  they held every sensor of the printer integrations, such as the Bambu Lab
  integration's MakerWorld account figures and profile name. The names you
  gave your devices are now left out too, also from slots and spools. If you
  posted a diagnostics file from an earlier version, check it for these.
- Fixed (Anycubic): a spool without a full weight overwrote the slot's spool
  weight with 1000 g. ReSpool now only writes a weight the spool has.
- Fixed (Spoolman): a spool without a full weight likewise overwrote the
  initial weight, and the price, set in Spoolman. What is left is now counted
  from Spoolman's own initial weight.
- README: links to the ReSpool app.

## 0.2.3 – 2026-12-27

- A print during which a reel is swapped is now split between the reels.
  Before, the reel in the slot when the print ended was charged for all of it.
  - Klipper, OctoPrint and custom slots with a printing entity: the old reel
    is charged what had been counted until the swap.
  - Anycubic, Bambu Lab and Elegoo report grams only when the print ends.
    ReSpool divides them by how far the print had got: by extruded length on
    Anycubic (it needs the `job_filament_used` sensor), by percent done on
    Bambu Lab and Elegoo, where the split is an estimate.
- A reel swapped while the printer is offline during a print: only what was
  printed out of sight is charged to neither reel. In 0.2.2 that was the whole
  print on Bambu Lab and Elegoo; on Anycubic the new reel could be charged for
  all of it.

## 0.2.2 – 2026-12-27

- Fixed: usage that arrived after a reel was swapped was charged to the new
  reel. When a reel leaves a slot while the printer or its ACE is offline, or
  in the two minutes after it returns, what the printer still reports for that
  slot is charged to neither reel, because nothing says which one used it.
  Klipper, OctoPrint and custom slots first charge the old reel what they had
  already read; on Bambu Lab and Elegoo it is the whole print, as those report
  it only at the end.
- New event `respool_unassigned` and a notice under **Settings → Repairs**
  with the grams that were not charged. The notice clears when the reel that
  was taken out is weighed or charged by hand.
- Fixed (Anycubic): putting in a reel the Anycubic integration already knew
  charged the difference between the two reels' totals as if it had been
  printed. The counter belongs to the reel, so ReSpool now starts from the new
  reel's figure.

## 0.2.1 – 2026-12-18

- Spools without a nickname are named by their colour: "Black PLA+" instead
  of "PLA+", in devices, the to-do list and the notifications. Names you gave
  stay. Entity ids that already exist do not change, and the app still shows
  the name it sent.
- The remaining-weight sensor has a `colors_hex` attribute with every colour
  of a multi-colour spool.
- No more Home Assistant warning that ReSpool removes devices in an outdated
  way, which would have stopped working in Home Assistant 2027.8. The tests
  now fail on any such warning.

## 0.2.0 – 2026-12-18

Less dependent on one brand: printers without a reel reader, printers no
adapter covers, and integrations that publish slots themselves.

- Contract (still `contract: 1`, additive): each adapter in `respool/info`
  has a `support` level (`verified`, `source` or `manual`); every slot has a
  `kind` (`slot` or `active`) and `reported_remaining_g`, filled for
  Anycubic from `…_filament_remaining`.
- Active spools (contract 4.1): one slot per printer that reports filament
  used per print but can't see reels. Only the user binds it; each finished
  or stopped print is charged to it with `source: "print"`, lengths turned
  into grams with the spool's own diameter and density.
- Moonraker / Klipper adapter (marcolivierarsenault/moonraker-home-assistant
  1.15.1): an active spool per printer, charged from each print's filament
  used when it completes, is cancelled or fails. Copes with the figure
  restarting at a new print, unavailable states and restarts of Home
  Assistant mid-print. Leaves usage to Spoolman only with **Read usage from
  Spoolman** on and Moonraker reporting the assigned spool there.
- OctoPrint adapter (core `octoprint`): an active spool per printer, charged
  when the print ends from OctoPrint's filament estimate for the file times
  the share printed. ReSpool reads `/api/job` with the OctoPrint
  integration's connection, during a print only, and never sends a command.
  SD card prints have no estimate and are not charged.
- Spoolman is optional for every printer. ReSpool counts Moonraker and
  OctoPrint prints itself; Spoolman gets a copy. New option **Read usage from
  Spoolman** (`spoolman.read_usage` in `respool/info`): off for new installs,
  on for existing ones with a Spoolman URL. With it off, ReSpool's remaining
  weight is sent when it changes and use another program records in
  Spoolman is not charged.
- Custom slots: describe a slot of any printer with its entities (material,
  reel loaded, colour, filament left, filament used, printing) from
  ReSpool's integration page; add, edit and delete them as config
  subentries.
- ReSpool slot contract ([docs/SLOT_CONTRACT.md](docs/SLOT_CONTRACT.md)): a
  neutral set of attributes any printer integration can publish; the new
  `contract` adapter reads them with no brand code, recognises reels by
  `tag_uid` or `sku`, and charges cumulative grams.
- No entity is read by two adapters: the slot contract and custom slots
  leave entities to the brand adapters, and the custom slot form refuses
  them.
- Field reports: diagnostics now include the printer integrations'
  devices, registry entries and states; `tests/fixtures/field/` replays
  reports through each adapter. [docs/FIELD_REPORTS.md](docs/FIELD_REPORTS.md)
  says what to send. The hardware report form asks for it.

## 0.1.0 – 2026-12-17

First version.

- Spool registry with one device per spool. Each spool has remaining weight,
  remaining percent, slot, location and running-low entities.
- A ReSpool device with the spool count, the running-low count and the total
  grams on hand.
- A "Filament to buy" to-do list, kept up to date as spools run low, are
  restocked or are archived.
- WebSocket API for the ReSpool app, contract version 1:
  - `respool/info`, `respool/spools` and `respool/slots`
  - `respool/apply`, with an idempotent log of the last 2,000 operations
  - `respool/subscribe`, which sends a snapshot and then changes
- The same operations as Home Assistant actions. `get_spools` and `get_slots`
  return data.
- Events: `respool_running_low`, `respool_empty` and `respool_consumed`.
- Adapters for Anycubic ACE, Bambu Lab AMS, Creality CFS, Elegoo Canvas,
  PrusaLink and manual slots. See the README for each adapter's support
  level.
- Optional Spoolman mirror, with a repair issue while Spoolman can't be
  reached.
- Repair issue when a printer integration refuses a write.
- Diagnostics with tag UIDs and Spoolman credentials removed.
- A blueprint that sends a phone notification when a spool runs low.
