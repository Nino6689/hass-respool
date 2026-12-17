# Changelog

## 0.1.0 – unreleased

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
