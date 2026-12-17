"""Helpers shared by adapters."""

from __future__ import annotations

import math
import re

from ..const import DEFAULT_DENSITY, FALLBACK_DENSITY
from ..models import SpoolEntry, to_float

HEX6 = re.compile(r"^#?([0-9a-fA-F]{6})")


def hex6(value: object) -> str | None:
    """Return #RRGGBB from #RRGGBB, #RRGGBBAA or RRGGBB; None otherwise."""
    if not isinstance(value, str):
        return None
    match = HEX6.match(value.strip())
    return f"#{match.group(1).upper()}" if match else None


def rgb(color_hex: str) -> tuple[int, int, int]:
    """Split #RRGGBB into integers."""
    value = color_hex.lstrip("#")
    return int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)


def material_base(material: str | None) -> str:
    """Return an upper-case material with punctuation removed, e.g. 'PA-CF' -> 'PACF'."""
    return re.sub(r"[^A-Z0-9]", "", (material or "").upper())


def density_for(spool: SpoolEntry) -> float:
    """Return the spool's density, or a typical one for its material."""
    density = to_float(spool.record.get("density"))
    if density and density > 0:
        return density
    base = material_base(spool.record.get("material"))
    for key, value in DEFAULT_DENSITY.items():
        if base.startswith(key):
            return value
    return FALLBACK_DENSITY


def mm_to_grams(length_mm: float, spool: SpoolEntry) -> float:
    """Convert a filament length to grams with the spool's diameter and density."""
    diameter = to_float(spool.record.get("diameter_mm")) or 1.75
    area_mm2 = math.pi * (diameter / 2) ** 2
    return length_mm * area_mm2 / 1000.0 * density_for(spool)
