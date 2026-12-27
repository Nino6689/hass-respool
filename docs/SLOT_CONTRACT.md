# ReSpool slot contract (version 1)

A short, brand-neutral way for any Home Assistant printer integration to
publish its filament slots so that [ReSpool](../README.md) picks them up with
no adapter written for that brand. It is a handful of state attributes on
entities the integration already has; nothing to import, no dependency on
ReSpool.

## 1. The slot entity

Publish **one `sensor` entity per filament slot** (an AMS tray, a box
position, a spool holder):

* it has a `unique_id`, so it is in the entity registry, and it belongs to a
  **device** (ReSpool groups slots by device and keys everything by registry
  ids, so users can rename entities freely);
* its state is up to you (the material name is a good choice). While the
  state is `unavailable` or `unknown`, ReSpool treats the slot as unknown and
  changes nothing;
* it carries the attributes below.

| attribute | type | required | meaning |
|---|---|---|---|
| `respool_slot_contract` | int | **yes** | `1`. Marks the entity and gives the contract version. |
| `slot` | int ≥ 0 | **yes** | The slot's number, **unique among this device's slot entities**. Shown to users as "Slot N", so use the number the printer shows. |
| `unit` | string | no | The unit holding the slot, e.g. `"Box 1"`. Without it, the device name is used when the device sits under a printer device (`via_device`). |
| `loaded` | bool | no | `true` while a reel is in the slot, `false` when it is empty. Leave it out (or `null`) when the printer can't tell; a slot reporting a `tag_uid` or `sku` then counts as loaded. |
| `material` | string | no | Material as the printer knows it, e.g. `"PLA"`, `"PETG-CF"`. |
| `color_hex` | string | no | `#RRGGBB`. |
| `colors_hex` | list of strings | no | Every colour of a multi-colour reel, `#RRGGBB` each. ReSpool shows `color_hex`, or the first of these without it. |
| `tag_uid` | string | no | Factory UID of the reel's NFC tag, hex (case and `:` separators don't matter). |
| `sku` | string | no | An identifier written on the reel's tag (for a ReSpool-written ACE tag, the `<BASE>-<UID6>` SKU). |
| `remaining_g` | number | no | Grams the printer reports left on the reel. |
| `remaining_pct` | number 0–100 | no | Share of the reel the printer reports left. |
| `filament_used_g` | number | no | Grams fed from this slot, **cumulative**: it only grows, and may drop back (to 0) when the reel changes. |
| `filament_used_entity` | string | no | Instead of `filament_used_g`: the entity id of a sensor counting the same thing, unit `g` (or `kg`), `state_class: total_increasing`. |

Give either `filament_used_g` or `filament_used_entity`, not both (if both are
there, the sensor wins). Unknown attributes are ignored, so later versions can
add fields; a later version that changes a meaning will raise the number.

## 2. What ReSpool does with it

* Each slot entity becomes a ReSpool slot with id
  `contract:<device id>:slot:0:<slot>`, printer = the device's parent (via
  device) or the device itself, so the id stays stable across renames.
* **Identity.** `tag_uid` matches a spool whose tag UIDs include it, or whose
  ReSpool ID was derived from it (contract §1). `sku` matches a spool alias
  `sku`, or `anycubic_sku`. A match binds the spool to the slot by itself;
  a slot that later reports a different identity releases it.
* **Loaded.** A binding is released when the slot goes from `loaded: true` to
  `loaded: false`, as for every brand.
* **Usage.** Increases of the cumulative grams are charged to the spool in
  the slot (`respool_consumed` with `source: "contract"`). A drop is taken as
  a new reel and charges nothing. Increases while Home Assistant was down are
  charged at the next start. Report them as the print goes on, not only when
  it ends: that is how a reel swapped mid-print gets only what it fed.
* **Swaps.** Make the used grams unavailable while the printer can't be
  reached (the slot's state, or the named sensor's). ReSpool can then tell
  that a reel was swapped in the gap. What the slot reports in the first two
  minutes after it returns is charged to neither reel, and
  `respool_unassigned` fires, unless the same reel is still in the slot.
* An entity that a brand adapter already reads (Anycubic, Bambu Lab,
  Creality, Elegoo, PrusaLink, Moonraker) stays with that adapter, so no
  slot or gram is counted twice.
* ReSpool never writes to the printer through this contract.

## 3. Example

Two slots of a box that sits under the printer device:

```yaml
sensor.acme_x1_box_slot_1:
  state: PLA
  attributes:
    respool_slot_contract: 1
    slot: 1
    unit: Box 1
    loaded: true
    material: PLA
    color_hex: "#2196F3"
    tag_uid: 04A1B2C3D4E5F6
    remaining_pct: 63
    filament_used_g: 412.5

sensor.acme_x1_box_slot_2:
  state: Empty
  attributes:
    respool_slot_contract: 1
    slot: 2
    unit: Box 1
    loaded: false
    filament_used_entity: sensor.acme_x1_box_slot_2_used   # total_increasing, g
```

In Python, an integration typically returns these from
`extra_state_attributes` of the slot sensor it already has.

## 4. Relation to the Anycubic integration

The Anycubic Cloud & LAN integration's `sensor.*_ace_slot_N` already carries
`slot`, `sku`, `color_hex`, `colors_hex` and `spool_loaded`, with grams in
`sensor.*_ace_slot_N_filament_used`. That is the same idea under other names;
ReSpool keeps reading it through its Anycubic adapter. An integration adopting
this contract uses the neutral names above (`loaded`, `filament_used_entity`).
