"""Spool records, slots and the remaining-weight maths (contract sections 2 and 4)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
import hashlib
import math
import re
from typing import Any
import uuid

from homeassistant.util import dt as dt_util

from .colour import colour_label
from .const import ALIAS_KEYS, DEFAULT_FULL_G, RESPOOL_NAMESPACE, TAG_FORMATS

# Fields the app owns. The integration stores them as sent.
APP_STRING_FIELDS = ("name", "brand", "material", "subtype", "tag_format")
APP_NUMBER_FIELDS = (
    "diameter_mm",
    "density",
    "nozzle_min_c",
    "nozzle_max_c",
    "bed_min_c",
    "bed_max_c",
    "full_g",
    "empty_spool_g",
)
# Last writer wins by updated_at.
LWW_FIELDS = ("price_per_kg", "currency", "location")
# Computed or integration-owned: never taken from an upsert.
COMPUTED_FIELDS = frozenset(
    {
        "consumed_g",
        "remaining_g",
        "remaining_pct",
        "running_low",
        "created_at",
        "updated_at",
        "slot",
        "measured_g",
        "measured_at",
        "archived_at",
        "id",
    }
)

HEX_RE = re.compile(r"^#?([0-9a-fA-F]{6})([0-9a-fA-F]{2})?$")

# Slot kinds (contract section 4).
SLOT_KIND_SLOT = "slot"
SLOT_KIND_ACTIVE = "active"

# Merge consecutive usage from the same source and slot inside this window,
# so a sensor that ticks every few seconds doesn't grow the history forever.
USAGE_MERGE_SECONDS = 900


class RecordError(ValueError):
    """An op or record failed validation. The message is shown to the caller."""


def utcnow_iso() -> str:
    """Return the current time as an ISO string in UTC."""
    return dt_util.utcnow().isoformat()


def parse_time(value: Any, field_name: str = "time") -> datetime:
    """Parse an ISO timestamp. Naive timestamps are taken as UTC."""
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        parsed = dt_util.parse_datetime(value)
        if parsed is None:
            raise RecordError(f"{field_name} is not an ISO 8601 timestamp")
    else:
        raise RecordError(f"{field_name} is not an ISO 8601 timestamp")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def normalise_id(value: Any) -> str:
    """Validate and normalise a ReSpool ID (lower case UUID with dashes)."""
    if not isinstance(value, str):
        raise RecordError("id must be a UUID string")
    try:
        return str(uuid.UUID(value))
    except ValueError as err:
        raise RecordError("id must be a UUID string") from err


def normalise_uid(value: Any) -> str:
    """Return a tag UID as upper-case hex with separators removed."""
    return re.sub(r"[^0-9A-F]", "", str(value).upper())


def respool_id_from_uid(uid_hex: str) -> str:
    """Derive the ReSpool ID from a tag's factory UID, as hex (contract section 1)."""
    cleaned = re.sub(r"[^0-9a-fA-F]", "", uid_hex)
    if not cleaned or len(cleaned) % 2:
        raise RecordError("UID must be an even number of hex digits")
    # uuid5 hashes the namespace bytes followed by the name bytes. The stdlib
    # only takes str names, so build it by hand to hash the raw UID bytes.
    digest = hashlib.sha1(RESPOOL_NAMESPACE.bytes + bytes.fromhex(cleaned)).digest()
    return str(uuid.UUID(bytes=digest[:16], version=5))


def normalise_hex(value: Any, field_name: str = "color_hex") -> str | None:
    """Normalise a colour to #RRGGBB (alpha dropped)."""
    if value in (None, ""):
        return None
    if not isinstance(value, str):
        raise RecordError(f"{field_name} must be a colour like #RRGGBB")
    match = HEX_RE.match(value.strip())
    if not match:
        raise RecordError(f"{field_name} must be a colour like #RRGGBB")
    return f"#{match.group(1).upper()}"


def as_number(value: Any, field_name: str, *, minimum: float | None = None) -> float | None:
    """Validate a number field. None clears it."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise RecordError(f"{field_name} must be a number")
    number = float(value)
    if not math.isfinite(number):
        raise RecordError(f"{field_name} must be a finite number")
    if minimum is not None and number < minimum:
        raise RecordError(f"{field_name} must be at least {minimum:g}")
    return number


def to_float(state: Any) -> float | None:
    """Return a state value as a float, or None when it isn't a number."""
    if state is None or isinstance(state, bool):
        return None
    try:
        number = float(state)
    except TypeError, ValueError:
        return None
    return number if math.isfinite(number) else None


@dataclass
class SpoolEntry:
    """A spool as the registry keeps it: the stored record plus bookkeeping."""

    record: dict[str, Any]
    # Usage charged after measured_at: {"at", "g", "source", "slot_id"}.
    usage: list[dict[str, Any]] = field(default_factory=list)
    # True once a real measurement (scale reading) has been recorded.
    measured: bool = False
    # Crossing flags so events fire once per crossing.
    low: bool = False
    empty: bool = False

    @property
    def id(self) -> str:
        """Return the ReSpool ID."""
        return self.record["id"]

    @property
    def archived(self) -> bool:
        """Return True when the spool is archived (used up)."""
        return bool(self.record.get("archived_at"))

    @property
    def known_full_g(self) -> float | None:
        """Return the full net weight the record gives, or None when it has none."""
        value = to_float(self.record.get("full_g"))
        return value if value is not None and value > 0 else None

    @property
    def full_g(self) -> float:
        """Return the spool's full net weight, or a guess when the record has none.

        The guess is for ReSpool's own sums. Anything written to a printer or
        to Spoolman over a figure of the user's has to use `known_full_g`.
        """
        return self.known_full_g or DEFAULT_FULL_G

    @property
    def measured_g(self) -> float:
        """Return the last measured net weight (full weight when never measured)."""
        if self.measured:
            value = to_float(self.record.get("measured_g"))
            if value is not None:
                return value
        return self.full_g

    @property
    def measured_at(self) -> datetime:
        """Return when measured_g was taken (created_at when never measured)."""
        if self.measured and self.record.get("measured_at"):
            return parse_time(self.record["measured_at"])
        return parse_time(self.record["created_at"])

    @property
    def consumed_g(self) -> float:
        """Return grams charged after measured_at (all usage when never measured)."""
        if not self.measured:
            return sum(item["g"] for item in self.usage)
        since = self.measured_at
        return sum(item["g"] for item in self.usage if parse_time(item["at"]) > since)

    @property
    def remaining_g(self) -> float:
        """Return remaining net grams, never below zero."""
        return max(0.0, self.measured_g - self.consumed_g)

    @property
    def remaining_pct(self) -> float:
        """Return remaining as a percentage of the full weight."""
        return min(100.0, max(0.0, self.remaining_g / self.full_g * 100.0))

    @property
    def slot_id(self) -> str | None:
        """Return the slot id the spool is bound to, if any."""
        slot = self.record.get("slot")
        return slot.get("slot_id") if isinstance(slot, dict) else None

    @property
    def display_name(self) -> str:
        """Return a human name for the spool.

        A name the person gave stands. One that only says what the reel is
        made of, which is what the app sends without a nickname, gets the
        colour in front: a shelf of reels all called "PLA" is no use.
        """
        name = str(self.record.get("name") or "").strip()
        brand, material, subtype = (
            str(self.record.get(key) or "").strip() for key in ("brand", "material", "subtype")
        )
        full = " ".join(p for p in (brand, material, subtype) if p)
        generic = {material, full, f"{brand} {material}".strip(), f"{material} {subtype}".strip()}
        if name and name.casefold() not in {g.casefold() for g in generic}:
            return name
        name = name or full
        colour = colour_label(self.record.get("color_hex"), self.record.get("colors_hex"))
        if name and colour:
            return f"{colour} {name}"
        return name or f"Spool {self.id[:8]}"

    @property
    def model(self) -> str | None:
        """Return brand + material, for the device model."""
        parts = [self.record.get("brand"), self.record.get("material")]
        joined = " ".join(str(p) for p in parts if p)
        return joined or None

    def is_running_low(self, threshold_pct: float) -> bool:
        """Return True when remaining is at or below the threshold."""
        return not self.archived and self.remaining_pct <= threshold_pct

    def add_usage(self, grams: float, source: str, slot_id: str | None, at: datetime) -> None:
        """Record usage, merging with the last item when it is the same run."""
        if self.usage:
            last = self.usage[-1]
            last_at = parse_time(last["at"])
            if (
                last.get("source") == source
                and last.get("slot_id") == slot_id
                and 0 <= (at - last_at).total_seconds() <= USAGE_MERGE_SECONDS
            ):
                last["g"] = round(last["g"] + grams, 3)
                last["at"] = at.isoformat()
                return
        self.usage.append(
            {"at": at.isoformat(), "g": round(grams, 3), "source": source, "slot_id": slot_id}
        )

    def prune_usage(self) -> None:
        """Drop usage at or before measured_at: it no longer affects remaining."""
        if not self.measured:
            return
        since = self.measured_at
        self.usage = [item for item in self.usage if parse_time(item["at"]) > since]

    def public(self, threshold_pct: float) -> dict[str, Any]:
        """Return the contract record."""
        out = strip_private(self.record)
        out.setdefault("aliases", {})
        out.setdefault("tag_uids", [])
        out.setdefault("slot", None)
        out.setdefault("archived_at", None)
        out["full_g"] = self.full_g
        out["measured_g"] = round(self.measured_g, 1)
        out["measured_at"] = self.measured_at.isoformat()
        out["consumed_g"] = round(self.consumed_g, 1)
        out["remaining_g"] = round(self.remaining_g, 1)
        out["remaining_pct"] = round(self.remaining_pct, 1)
        out["running_low"] = self.is_running_low(threshold_pct)
        return out

    def to_store(self) -> dict[str, Any]:
        """Serialise for storage."""
        return {
            "record": self.record,
            "usage": self.usage,
            "measured": self.measured,
            "low": self.low,
            "empty": self.empty,
        }

    @classmethod
    def from_store(cls, data: dict[str, Any]) -> SpoolEntry:
        """Load from storage."""
        return cls(
            record=dict(data["record"]),
            usage=list(data.get("usage", [])),
            measured=bool(data.get("measured", False)),
            low=bool(data.get("low", False)),
            empty=bool(data.get("empty", False)),
        )


def apply_app_fields(record: dict[str, Any], partial: dict[str, Any]) -> None:
    """Validate and copy app-owned and pass-through fields from an upsert."""
    for key in APP_STRING_FIELDS:
        if key in partial:
            value = partial[key]
            if value is not None and not isinstance(value, str):
                raise RecordError(f"{key} must be a string")
            if key == "tag_format" and value is not None and value not in TAG_FORMATS:
                raise RecordError(f"tag_format {value!r} is not one the contract knows")
            record[key] = value
    for key in APP_NUMBER_FIELDS:
        if key in partial:
            minimum = 0.0 if key in ("full_g", "empty_spool_g", "diameter_mm", "density") else None
            record[key] = as_number(partial[key], key, minimum=minimum)
    if "full_g" in partial and record.get("full_g") == 0:
        raise RecordError("full_g must be more than 0")
    if "color_hex" in partial:
        record["color_hex"] = normalise_hex(partial["color_hex"])
    if "colors_hex" in partial:
        colors = partial["colors_hex"]
        if colors is None:
            record["colors_hex"] = []
        elif isinstance(colors, list):
            record["colors_hex"] = [normalise_hex(c, "colors_hex") for c in colors if c]
        else:
            raise RecordError("colors_hex must be a list of colours")
    if "tag_uids" in partial:
        uids = partial["tag_uids"]
        if uids is None:
            uids = []
        if not isinstance(uids, list) or not all(isinstance(u, str) for u in uids):
            raise RecordError("tag_uids must be a list of strings")
        record["tag_uids"] = [u.upper() for u in uids]
    if "aliases" in partial:
        merge_aliases(record, partial["aliases"])
    # Unknown keys are kept and passed through (contract section 2).
    known = (
        set(APP_STRING_FIELDS)
        | set(APP_NUMBER_FIELDS)
        | set(LWW_FIELDS)
        | COMPUTED_FIELDS
        | {"color_hex", "colors_hex", "tag_uids", "aliases"}
    )
    for key, value in partial.items():
        if key not in known:
            record[key] = value


def merge_aliases(record: dict[str, Any], aliases: Any) -> None:
    """Merge an aliases object. A null value removes that alias."""
    if aliases is None:
        return
    if not isinstance(aliases, dict):
        raise RecordError("aliases must be an object")
    current = dict(record.get("aliases") or {})
    for key, value in aliases.items():
        if value is None or value == "":
            current.pop(key, None)
        elif isinstance(value, str | int) and not isinstance(value, bool):
            current[key] = str(value)
        else:
            raise RecordError(f"alias {key} must be a string")
    record["aliases"] = current


def apply_lww_fields(
    record: dict[str, Any], partial: dict[str, Any], incoming_at: datetime
) -> bool:
    """Apply price/currency/location if the writer is newer. Returns True if applied."""
    if not any(key in partial for key in LWW_FIELDS):
        return False
    current_at = record.get("_lww_at")
    if current_at and parse_time(current_at) > incoming_at:
        return False
    if "price_per_kg" in partial:
        record["price_per_kg"] = as_number(partial["price_per_kg"], "price_per_kg", minimum=0)
    if "currency" in partial:
        value = partial["currency"]
        if value is not None and not isinstance(value, str):
            raise RecordError("currency must be a string")
        record["currency"] = value
    if "location" in partial:
        value = partial["location"]
        if value is not None and not isinstance(value, str):
            raise RecordError("location must be a string")
        record["location"] = value
    record["_lww_at"] = incoming_at.isoformat()
    return True


def strip_private(record: dict[str, Any]) -> dict[str, Any]:
    """Remove bookkeeping keys (leading underscore) from a record."""
    return {key: value for key, value in record.items() if not key.startswith("_")}


def known_alias(key: str) -> bool:
    """Return True for an alias key the contract defines."""
    return key in ALIAS_KEYS


@dataclass
class Slot:
    """A printer slot as an adapter sees it (contract section 4)."""

    slot_id: str
    adapter: str
    printer: str | None
    unit: str | None
    label: str
    loaded: bool | None
    material: str | None = None
    color_hex: str | None = None
    reported_remaining_pct: float | None = None
    printer_key: dict[str, str] = field(default_factory=dict)
    can_write: bool = False
    write_note: str | None = None
    # "slot" (a position the printer reports reels in) or "active" (contract 4.1).
    kind: str = SLOT_KIND_SLOT
    reported_remaining_g: float | None = None
    # Not part of the contract: used by the adapter for writes and attribution.
    context: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)

    @property
    def is_active(self) -> bool:
        """Return True for an active-spool slot (contract 4.1)."""
        return self.kind == SLOT_KIND_ACTIVE

    def public(self, spool_id: str | None) -> dict[str, Any]:
        """Return the contract slot object."""
        active = self.is_active
        return {
            "slot_id": self.slot_id,
            "adapter": self.adapter,
            "printer": self.printer,
            "unit": self.unit,
            "label": self.label,
            # An active slot holds whatever the user bound to it.
            "loaded": spool_id is not None if active else self.loaded,
            "material": self.material,
            "color_hex": self.color_hex,
            "reported_remaining_pct": self.reported_remaining_pct,
            "kind": self.kind,
            "reported_remaining_g": self.reported_remaining_g,
            "printer_key": {} if active else dict(self.printer_key),
            "spool_id": spool_id,
            "can_write": self.can_write,
            "write_note": self.write_note,
        }
