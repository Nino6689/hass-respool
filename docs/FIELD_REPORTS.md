# Field reports

Most adapters are written from the printer integration's source code
(support level `source`). A report from a real printer is what turns one into
`verified`, and every report becomes a test that replays it, so a fix stays
fixed.

## For testers: what to send

Open a **Hardware report** issue and attach:

1. **ReSpool's diagnostics, before a print.** In Home Assistant go to
   **Settings → Devices & services → ReSpool → ⋮ → Download diagnostics**.
   Do this with the reel loaded and, if you use the app, assigned.
2. **ReSpool's diagnostics, after the same print** has finished (wait a
   minute after it ends).
3. **During the print (if you can).** For printers that report usage per
   print (Bambu Lab, Elegoo, Moonraker / Klipper, OctoPrint, custom slots with
   a printing entity) a third file taken mid-print shows ReSpool the print starting.
4. **What the printer or slicer says the print used** (grams, or metres of
   filament), and which reel was in which slot.
5. **What ReSpool showed and what you expected**: the slot, the spool's
   remaining weight before and after, anything that looked wrong.
6. The printer integration's name and version (from HACS or its
   integration page), and ReSpool's version.

The diagnostics file has a section `printer_integrations`: the entities
ReSpool's adapters and custom slots follow, with their registry entries,
states and devices. That is everything an adapter reads; the printer
integration's other entities are left out. If ReSpool doesn't show your
printer or a slot at all, say so and list the entities it should have read,
because they are not in the file. For OctoPrint it
also holds, under the `octoprint` adapter's `jobs`, the last answer ReSpool
read from OctoPrint's `/api/job`: filament length per tool, completion and
state, without the file name. OctoPrint's address and API key are never in
the file.

**Privacy.** Tag UIDs, credentials and the names you gave your devices are
removed. The file still holds your spools (names, locations, prices), entity
ids, and the device names and unique ids the printer integration made. Entity
ids can contain a name you gave, the others a printer's serial number or MAC
address. You may replace those before sending, as long as you replace each one
the same way everywhere in all files.

## For maintainers: turning a report into a test

Each case is one JSON file, `tests/fixtures/field/<adapter>/<case>.json`,
where `<adapter>` is the adapter key (`anycubic`, `bambu`, `creality`,
`elegoo`, `prusalink`, `moonraker`, `octoprint`, `contract`, `custom`,
`manual`).
`tests/test_field_reports.py` replays every file through Home Assistant with
ReSpool's default options and checks the result. The seed cases in that
folder are worked examples.

1. **Printers.** From the *before* file, copy the three lists under
   `data.printer_integrations` to the top level of the case:

   ```bash
   jq '.data.printer_integrations' before.json > case.json
   ```

   Keep `unique_id`, `translation_key`, `platform`, `device_id` and the
   attributes as they are: adapters recognise entities by them. Replace
   serials, MACs and names consistently if the tester didn't. Device ids can
   stay as they are, or become short names like `"printer"`; they only need to
   match between `devices`, `entities` and the `{device:…}` placeholders.

2. **Spools and bindings** (`ops`): `respool/apply` operations run before
   the replay, in order. Usually an `upsert` per spool in play (material,
   `diameter_mm`, `density`, `full_g`, and the aliases or tag UIDs that let a
   printer recognise it; redacted tag UIDs need a made-up value), then an
   `assign` for each spool the user bound by hand. Write slot ids with the
   placeholder `{device:<device id>}`, e.g.
   `"moonraker:{device:printer}:active:0:0"`.

3. **What happened** (`steps`): the states that changed, in order. Compare
   the *before*, *during* and *after* files and add one step per change that
   matters (a print state, a filament figure). A state written without
   `"attributes"` keeps its current attributes. Add `"advance": <seconds>`
   to a step when the adapter waits before charging: 5 s after a print ends
   for Moonraker, OctoPrint and custom or slot-contract meters, 3 s for
   Elegoo. For OctoPrint, give the case an `octoprint` entry in `subentries`
   with a made-up connection (`device_id`, `url`, `api_key`, `verify_ssl`), and
   the steps an `http` list: `{"url": "http://<host>/api/job", "json": <jobs
   entry>}` before the state change that makes ReSpool read it. The
   `octoprint/` seed case is a worked example.

4. **What should come out** (`expect`):
   * `slots`: for each slot to check, its `slot_id` and the fields that
     matter (`loaded`, `material`, `spool_id`, `kind`, …). Only the fields
     given are compared.
   * `slot_count` (optional): how many slots this adapter shows.
   * `charges`: every `respool_consumed` event, in order, with `id`,
     `grams` (to ±0.01 g), `source` and `slot_id`. Use the figure the printer
     or slicer reported, not what ReSpool did, so a wrong adapter fails.
   * `consumed` (optional): `{spool id: grams}` at the end.

   Optional top-level keys: `options` (ReSpool options to change),
   `subentries` (custom slots and OctoPrint connections, with a fixed
   `subentry_id`) and
   `manual_slots` (`{key: {"name", "printer"}}`). Add a `description` and a
   `source` (issue number, printer, integration version).

5. **Run it**:

   ```bash
   .venv/bin/python -m pytest tests/test_field_reports.py -k <case>
   ```

   If it fails, the adapter is wrong (or the case is): fix the adapter and
   keep the case as its regression test. Once an adapter has passing cases
   from real printers covering its slots and its usage, its `support` can
   become `verified` and the README table can say so.
