"""Plain colour words, so two reels of one material can be told apart by name."""

from __future__ import annotations

from collections.abc import Sequence
import colorsys

# Upper edge of each hue band, in degrees.
_HUES = (
    (15, "Red"),
    (42, "Orange"),
    (70, "Yellow"),
    (165, "Green"),
    (195, "Turquoise"),
    (255, "Blue"),
    (290, "Purple"),
    (340, "Pink"),
    (360, "Red"),
)


def colour_word(hex_value: str) -> str:
    """Return the everyday name nearest to a #RRGGBB colour."""
    red, green, blue = (int(hex_value[i : i + 2], 16) / 255 for i in (1, 3, 5))
    hue, saturation, value = colorsys.rgb_to_hsv(red, green, blue)
    hue *= 360
    if value < 0.2:
        return "Black"
    if saturation < 0.12:
        return "White" if value > 0.9 else "Grey"
    if 15 <= hue < 60 and saturation < 0.4 and value > 0.7:
        return "Beige"
    if 10 <= hue < 45 and value < 0.65:
        return "Brown"
    word = next(name for edge, name in _HUES if hue <= edge)
    return "Pink" if word == "Red" and saturation < 0.5 and value > 0.8 else word


def colour_label(color_hex: str | None, colors_hex: Sequence[str] | None) -> str | None:
    """Name a reel's colour; several different ones read as multicolour."""
    colours = list(dict.fromkeys(colors_hex or ([color_hex] if color_hex else [])))
    if not colours:
        return None
    return colour_word(colours[0]) if len(colours) == 1 else "Multicolour"
