"""Colour words and the names built from them."""

from __future__ import annotations

import pytest

from custom_components.respool.colour import colour_label, colour_word
from custom_components.respool.models import SpoolEntry


@pytest.mark.parametrize(
    ("value", "word"),
    [
        ("#1A1A1A", "Black"),
        ("#212721", "Black"),
        ("#FFFFFF", "White"),
        ("#F0F0ED", "White"),
        ("#75787B", "Grey"),
        ("#E10600", "Red"),
        ("#FF0040", "Red"),
        ("#FF7A00", "Orange"),
        ("#FFD500", "Yellow"),
        ("#2E7D32", "Green"),
        ("#00B8B0", "Turquoise"),
        ("#2196F3", "Blue"),
        ("#0A2F8C", "Blue"),
        ("#7B1FA2", "Purple"),
        ("#FF69B4", "Pink"),
        ("#FFB6C1", "Pink"),
        ("#6B3F22", "Brown"),
        ("#F5E6C8", "Beige"),
    ],
)
def test_colour_word(value: str, word: str) -> None:
    assert colour_word(value) == word


def test_colour_label() -> None:
    assert colour_label(None, None) is None
    assert colour_label("#FF0000", []) == "Red"
    assert colour_label("#FF0000", ["#FF0000", "#FF0000"]) == "Red"
    assert colour_label("#FF0000", ["#FF0000", "#00FF00"]) == "Multicolour"


@pytest.mark.parametrize(
    ("record", "name"),
    [
        ({"name": "PLA+", "material": "PLA+", "color_hex": "#1A1A1A"}, "Black PLA+"),
        (
            {"name": "SUNLU PETG", "brand": "SUNLU", "material": "PETG", "color_hex": "#FFFFFF"},
            "White SUNLU PETG",
        ),
        ({"material": "PLA", "subtype": "Silk", "color_hex": "#E10600"}, "Red PLA Silk"),
        ({"name": "PLA", "material": "PLA"}, "PLA"),
        ({"name": "Kitchen reel", "material": "PLA", "color_hex": "#1A1A1A"}, "Kitchen reel"),
        ({}, "Spool abcdef12"),
    ],
)
def test_display_name(record: dict, name: str) -> None:
    assert SpoolEntry(record={"id": "abcdef12-0000"} | record).display_name == name
