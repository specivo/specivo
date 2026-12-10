"""WCAG contrast helpers for colours chosen by users (avatar and project colours).

Text drawn on such a colour takes whichever of dark or white reads better, so
initials stay legible on every palette entry, light or dark.
"""

from __future__ import annotations

import re

# The dark text the design tokens use on light fills (--sp-accent-text).
DARK_TEXT = "#1f1a10"
LIGHT_TEXT = "#ffffff"

_HEX = re.compile(r"#?([0-9a-fA-F]{3}|[0-9a-fA-F]{6})")


def _channels(colour: str) -> tuple[int, int, int] | None:
    match = _HEX.fullmatch(colour.strip())
    if not match:
        return None
    hex_ = match.group(1)
    if len(hex_) == 3:
        hex_ = "".join(c * 2 for c in hex_)
    return (int(hex_[0:2], 16), int(hex_[2:4], 16), int(hex_[4:6], 16))


def relative_luminance(colour: str) -> float:
    """WCAG relative luminance of a #rgb or #rrggbb colour."""
    channels = _channels(colour)
    if channels is None:
        raise ValueError(f"not a hex colour: {colour!r}")

    def linear(value: int) -> float:
        s = value / 255
        return s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4

    r, g, b = (linear(c) for c in channels)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(a: str, b: str) -> float:
    """WCAG contrast ratio of two hex colours (1 to 21)."""
    hi, lo = sorted((relative_luminance(a), relative_luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def readable_text_on(background: str) -> str:
    """The text colour, dark or white, with the higher contrast on *background*.

    A value that is not a hex colour (a CSS variable, a name) gets white, the
    colour such fills used before.
    """
    if _channels(background) is None:
        return LIGHT_TEXT
    dark = contrast_ratio(DARK_TEXT, background)
    light = contrast_ratio(LIGHT_TEXT, background)
    return DARK_TEXT if dark > light else LIGHT_TEXT
