# End-to-end run

This run puts ReSpool inside a real Home Assistant. A stand-in Anycubic
integration plays the printer, and a WebSocket client plays the ReSpool app.

**Run:** 2026-12-17, Home Assistant 2026.10.4, Python 3.14.3, macOS. The last
run finished with exit code 0.

## Setup

- **Home Assistant**: a clean uv venv with only
  `homeassistant==2026.10.4` installed. Home Assistant installed its own
  core requirements, such as the frontend, on first start.
- **Config dir**: a scratch directory, rebuilt on each run.
- **`configuration.yaml`**: `http` on 127.0.0.1:18123, `api`, `config`, and
  the stand-in `anycubic_cloud`. No `default_config`.
- **ReSpool**: a copy of `custom_components/respool` from this repository.
- **Stand-in Anycubic**: [`e2e/custom_components/anycubic_cloud`](../e2e/custom_components/anycubic_cloud).
  It was written for this test and contains no code from the real
  integration. It copies the real integration's public interface:
  - a Kobra S1 printer device, with an ACE Pro device under it
    (`via_device_id`)
  - per slot, `sensor` `ace_slot_N` with the same attributes as the house
    install, `sensor` `ace_slot_N_filament_used` (g, total increasing) and
    `number` `ace_slot_N_spool_weight`
  - unique_ids `<mac>-<key>`, translation_key = key
  - the `multi_color_box_set_slot_<material>` actions, with the real fields
  - `anycubic_cloud.fake_print`, which adds grams to a slot's
    `filament_used`, as a finished print does

  Slots 1–3 start loaded with PLA, using the colours and SKUs from the house
  install. Slot 3 has no SKU and a spool weight of 750 g. Slot 4 is empty.
- **App**: [`e2e/run_e2e.py`](../e2e/run_e2e.py). It logs in through the
  normal auth flow as a throwaway user created with `hass --script auth`,
  then only uses the WebSocket API and two REST calls for the config flow.

To repeat the run:

```bash
uv venv --python 3.14 /tmp/e2e-venv
uv pip install --python /tmp/e2e-venv/bin/python homeassistant==2026.10.4
/tmp/e2e-venv/bin/python e2e/run_e2e.py /tmp/respool-e2e
```

## What happened

The full transcript is printed by the script and saved as `transcript.md` in
the config dir. Excerpts are below. IDs are from this run.

### 1. Set up and `respool/info`

The config flow created the entry. `respool/info` returned:

```json
{"contract": 1, "version": "0.1.0", "low_threshold_pct": 15.0,
 "spoolman": {"enabled": false, "url": null},
 "adapters": [{"key": "anycubic", "ready": true}, {"key": "bambu", "ready": false},
              {"key": "creality", "ready": false}, {"key": "elegoo", "ready": false},
              {"key": "prusalink", "ready": false}, {"key": "manual", "ready": true}]}
```

### 2. `respool/subscribe`

The first message was a snapshot with 0 spools and the 4 ACE slots, for
example `anycubic:<printer device id>:ace:0:2`, labelled `ACE Pro · Slot 3`,
showing PLA `#212721`.

### 3. `respool/apply`: upsert, measure, assign

The app sent three operations:

- `e2e-op-1`: upsert Blue PLA (Anycubic, PLA, `#2196F3`, full 1000 g)
- `e2e-op-2`: measure 200 g
- `e2e-op-3`: assign to ACE slot 3

Results:

```json
[{"op_id": "e2e-op-1", "ok": true, "created": true},
 {"op_id": "e2e-op-2", "ok": true},
 {"op_id": "e2e-op-3", "ok": true,
  "write": {"ok": true, "note": "Set PLA and #2196F3 on the slot."}}]
```

Sending the same three operations again returned `ok: true, replayed: true`
for each. Nothing was applied twice.

The subscription received these updates, in this order:

1. A `spool` update: 1000 g remaining.
2. A `spool` update: measured 200 g, 200 g remaining.
3. A `spool` update: bound to `…:ace:0:2`.
4. A `slots` update: slot 3 holds the spool.
5. A second `slots` update: slot 3 now shows `#2196F3`, after the stand-in
   applied the write.

The stand-in recorded the calls ReSpool made:

```json
[{"action": "multi_color_box_set_slot_pla", "config_entry": "<entry id>",
  "device_id": "<printer device id>", "box_id": 0, "slot_number": 3,
  "slot_color_red": 33, "slot_color_green": 150, "slot_color_blue": 243},
 {"action": "number.set_value", "slot": 3, "value": 1000.0}]
```

The second call copies the spool's full weight, 1000 g, to the slot's spool
weight number, which was 750 g.

### 4. A reel the printer already knows

The app upserted a second spool with the alias `anycubic_sku`
`AHPLGY-106-A30001`, which the ACE reports in slot 1. ReSpool bound it to
`…:ace:0:0` without being asked to assign it.

### 5. A print: `filament_used` goes up by 60 g

`anycubic_cloud.fake_print` with slot 3 and 60 g produced:

```json
respool_consumed:    {"id": "098fa6cb-…", "grams": 60.0, "source": "anycubic",
                      "slot_id": "anycubic:<printer>:ace:0:2"}
respool_running_low: {"id": "098fa6cb-…", "name": "Blue PLA",
                      "remaining_g": 140.0, "remaining_pct": 14.0}
```

The subscription received one `spool` update: 60 g consumed, 140 g remaining,
`running_low: true`.

The "Filament to buy" to-do list, `todo.respool_filament_to_buy`, then held:

```json
[{"summary": "Blue PLA", "description": "Anycubic PLA #2196F3. 140 g left (14%)",
  "status": "needs_action"}]
```

Entity states:

| Entity | State |
| --- | --- |
| `sensor.blue_pla_remaining` | 140.0 |
| `sensor.blue_pla_remaining_percent` | 14.0 |
| `binary_sensor.blue_pla_running_low` | on |
| `sensor.blue_pla_slot` | Anycubic Kobra S1 · ACE Pro · Slot 3 |
| `sensor.respool_spools` | 2 |
| `sensor.respool_spools_running_low` | 1 |
| `sensor.respool_filament_on_hand` | 1140.0 |

### 6. Restart

After Home Assistant was stopped and started again:

- `respool/spools` still showed Blue PLA in slot 3, with 140 g remaining and
  running low.
- Resending `e2e-op-1` returned `replayed: true`. The op log survived the
  restart.

### 7. Log

The Home Assistant log had no ERROR lines from ReSpool. The only warnings
were the standard "custom integration not tested" notices.

## Bugs this run found, now fixed

- **`respool/apply` failed on a crashing write action.** The first run's
  stand-in had a bug: its action handler ran outside the event loop, so Home
  Assistant raised `RuntimeError`. ReSpool only caught `HomeAssistantError`,
  so the whole `respool/apply` call failed with `unknown_error`, including
  the upsert and measure in the same batch.

  ReSpool now treats any exception from a printer integration's action as a
  refused write: the bind stands, a repair issue is raised, and the error is
  returned in `write`. The test
  `test_slot_write_crash_does_not_fail_the_batch` covers this.
- **The stand-in's handler.** Its own bug is fixed too.

## What this run does not show

- It uses a stand-in, not the real Anycubic integration or a printer. The
  entity shapes come from a real install. The slot action and the
  spool-weight number were never called on a real ACE.
- It doesn't cover Spoolman, Bambu Lab, Creality, Elegoo or PrusaLink. Those
  are covered by the unit tests against fixtures.
