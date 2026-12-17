"""Record maths and validation (contract section 2)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import hashlib
import uuid

import pytest

from custom_components.respool.const import RESPOOL_NAMESPACE
from custom_components.respool.models import (
    RecordError,
    Slot,
    SpoolEntry,
    apply_app_fields,
    apply_lww_fields,
    as_number,
    merge_aliases,
    normalise_hex,
    normalise_id,
    parse_time,
    respool_id_from_uid,
    to_float,
)

T0 = datetime(2026, 12, 17, 9, 0, tzinfo=UTC)


def entry(**record) -> SpoolEntry:
    base = {"id": str(uuid.uuid4()), "created_at": T0.isoformat(), "full_g": 1000.0}
    return SpoolEntry(record=base | record)


def test_respool_id_from_uid_is_uuid5_over_uid_bytes() -> None:
    uid = "04A1B2C3D4E5F6"
    expected = hashlib.sha1(RESPOOL_NAMESPACE.bytes + bytes.fromhex(uid)).digest()
    result = uuid.UUID(respool_id_from_uid(uid))
    assert result.version == 5
    assert result.bytes[:6] == expected[:6]
    # Separators and case don't matter; the same tag always gives the same ID.
    assert respool_id_from_uid("04:a1:b2:c3:d4:e5:f6") == str(result)
    with pytest.raises(RecordError):
        respool_id_from_uid("abc")


def test_normalise_id_and_hex() -> None:
    upper = "6F1C1D1E-6B1A-5A4C-9C55-2A1D3F4E5A6B"
    assert normalise_id(upper) == upper.lower()
    for bad in (None, 12, "not-a-uuid"):
        with pytest.raises(RecordError):
            normalise_id(bad)
    assert normalise_hex("2e7d32") == "#2E7D32"
    assert normalise_hex("#2E7D32FF") == "#2E7D32"
    assert normalise_hex(None) is None
    assert normalise_hex("") is None
    for bad in ("#12345", 5, "#GGGGGG"):
        with pytest.raises(RecordError):
            normalise_hex(bad)


def test_numbers_and_times() -> None:
    assert as_number(None, "x") is None
    assert as_number(3, "x") == 3.0
    for bad in (True, "1", float("inf")):
        with pytest.raises(RecordError):
            as_number(bad, "x")
    with pytest.raises(RecordError):
        as_number(-1, "x", minimum=0)
    assert to_float("1.5") == 1.5
    assert to_float(None) is None
    assert to_float(True) is None
    assert to_float("nan") is None
    assert to_float("abc") is None
    naive = parse_time("2026-12-17T09:00:00")
    assert naive.tzinfo is not None
    assert parse_time(T0) == T0
    for bad in ("yesterday", 5):
        with pytest.raises(RecordError):
            parse_time(bad)


def test_unmeasured_spool_starts_full() -> None:
    spool = entry()
    assert spool.measured_g == 1000
    assert spool.measured_at == T0
    assert spool.remaining_g == 1000
    assert spool.remaining_pct == 100


def test_remaining_is_measured_minus_usage_since_measurement() -> None:
    spool = entry()
    spool.add_usage(50, "anycubic", "s1", T0 + timedelta(hours=1))
    assert spool.remaining_g == 950
    spool.record["measured_g"] = 812.0
    spool.record["measured_at"] = (T0 + timedelta(hours=2)).isoformat()
    spool.measured = True
    # Usage before the measurement no longer counts.
    assert spool.consumed_g == 0
    assert spool.remaining_g == 812
    spool.add_usage(41.2, "anycubic", "s1", T0 + timedelta(hours=5))
    assert spool.remaining_g == pytest.approx(770.8)
    assert spool.public(15)["remaining_pct"] == 77.1
    spool.prune_usage()
    assert len(spool.usage) == 1


def test_usage_merges_within_window_and_never_goes_negative() -> None:
    spool = entry()
    spool.add_usage(10, "a", "s", T0 + timedelta(minutes=1))
    spool.add_usage(5, "a", "s", T0 + timedelta(minutes=5))
    spool.add_usage(5, "b", "s", T0 + timedelta(minutes=6))
    spool.add_usage(5, "a", "s", T0 + timedelta(hours=3))
    assert [item["g"] for item in spool.usage] == [15, 5, 5]
    spool.add_usage(5000, "a", "s", T0 + timedelta(hours=4))
    assert spool.remaining_g == 0
    assert spool.remaining_pct == 0


def test_running_low_respects_threshold_and_archive() -> None:
    spool = entry()
    spool.add_usage(860, "a", None, T0 + timedelta(minutes=1))
    assert spool.is_running_low(15)
    assert not spool.is_running_low(10)
    spool.record["archived_at"] = T0.isoformat()
    assert not spool.is_running_low(15)


def test_display_name_and_model() -> None:
    spool = entry(brand="eSUN", material="PETG", subtype="CF")
    assert spool.display_name == "eSUN PETG CF"
    assert spool.model == "eSUN PETG"
    assert entry(name="Shelf PETG").display_name == "Shelf PETG"
    bare = entry()
    assert bare.display_name.startswith("Spool ")
    assert bare.model is None
    assert entry(full_g=0).full_g == 1000


def test_public_record_hides_bookkeeping_and_keeps_unknown_keys() -> None:
    spool = entry(_lww_at=T0.isoformat(), future_field={"x": 1})
    public = spool.public(15)
    assert "_lww_at" not in public
    assert public["future_field"] == {"x": 1}
    assert public["aliases"] == {}
    assert public["slot"] is None
    assert SpoolEntry.from_store(spool.to_store()).record == spool.record


def test_apply_app_fields_validates() -> None:
    record: dict = {}
    apply_app_fields(
        record,
        {
            "name": "Green",
            "full_g": 750,
            "color_hex": "2e7d32",
            "colors_hex": ["#2E7D32", "", "112233"],
            "tag_uids": ["04a1"],
            "aliases": {"anycubic_sku": "AHPEBW-102-A7F3C2", "spoolman_id": 7},
            "tag_format": "openprinttag",
            "remaining_g": 1,  # computed: ignored
            "brand_new_key": "kept",
        },
    )
    assert record["color_hex"] == "#2E7D32"
    assert record["colors_hex"] == ["#2E7D32", "#112233"]
    assert record["tag_uids"] == ["04A1"]
    assert record["aliases"]["spoolman_id"] == "7"
    assert "remaining_g" not in record
    assert record["brand_new_key"] == "kept"
    apply_app_fields(record, {"colors_hex": None, "tag_uids": None})
    assert record["colors_hex"] == []
    assert record["tag_uids"] == []
    for bad in (
        {"name": 5},
        {"tag_format": "nfc"},
        {"full_g": 0},
        {"full_g": -1},
        {"colors_hex": "red"},
        {"tag_uids": [1]},
        {"aliases": []},
        {"aliases": {"anycubic_sku": True}},
    ):
        with pytest.raises(RecordError):
            apply_app_fields({}, bad)


def test_aliases_merge_and_remove() -> None:
    record = {"aliases": {"anycubic_sku": "A", "bambu_tray_uuid": "B"}}
    merge_aliases(record, {"anycubic_sku": None, "spoolman_id": "3"})
    assert record["aliases"] == {"bambu_tray_uuid": "B", "spoolman_id": "3"}
    merge_aliases(record, None)
    assert record["aliases"]["spoolman_id"] == "3"


def test_last_writer_wins_for_price_currency_location() -> None:
    record: dict = {}
    assert not apply_lww_fields(record, {"name": "x"}, T0)
    assert apply_lww_fields(record, {"location": "Shelf 2", "price_per_kg": 18.5}, T0)
    assert not apply_lww_fields(record, {"location": "Old"}, T0 - timedelta(minutes=1))
    assert record["location"] == "Shelf 2"
    assert apply_lww_fields(record, {"currency": "GBP"}, T0 + timedelta(minutes=1))
    for bad in ({"location": 5}, {"currency": 5}, {"price_per_kg": -1}):
        with pytest.raises(RecordError):
            apply_lww_fields({}, bad, T0)


def test_slot_public_shape() -> None:
    slot = Slot(
        slot_id="manual:x:manual:0:0",
        adapter="manual",
        printer=None,
        unit=None,
        label="L",
        loaded=True,
    )
    public = slot.public("abc")
    assert set(public) == {
        "slot_id",
        "adapter",
        "printer",
        "unit",
        "label",
        "loaded",
        "material",
        "color_hex",
        "reported_remaining_pct",
        "kind",
        "reported_remaining_g",
        "printer_key",
        "spool_id",
        "can_write",
        "write_note",
    }
    assert public["spool_id"] == "abc"
    assert public["kind"] == "slot"
    assert public["reported_remaining_g"] is None
