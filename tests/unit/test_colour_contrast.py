"""Text on user-chosen colours (avatar initials, colour swatches) picks dark or white."""

from __future__ import annotations

import pytest

from specivo.core.colour_contrast import DARK_TEXT, LIGHT_TEXT, contrast_ratio, readable_text_on
from specivo.core.constants import DEFAULT_AVATAR_PALETTE

pytestmark = [pytest.mark.unit]


def test_known_ratios() -> None:
    assert contrast_ratio("#000000", "#ffffff") == pytest.approx(21.0)
    assert contrast_ratio("#c49a3c", "#ffffff") == pytest.approx(2.61, abs=0.01)
    assert contrast_ratio("#fff", "#FFFFFF") == pytest.approx(1.0)


@pytest.mark.parametrize(
    ("background", "expected"),
    [("#c49a3c", DARK_TEXT), ("#E07B6C", DARK_TEXT), ("#1a1a2e", LIGHT_TEXT), ("#7C3AED", LIGHT_TEXT)],
)
def test_picks_the_more_legible_text(background: str, expected: str) -> None:
    assert readable_text_on(background) == expected


@pytest.mark.parametrize("value", ["var(--sp-accent)", "", "gold", "#12"])
def test_non_hex_values_keep_white(value: str) -> None:
    assert readable_text_on(value) == LIGHT_TEXT


@pytest.mark.parametrize("colour", DEFAULT_AVATAR_PALETTE)
def test_default_palette_initials_reach_normal_text_contrast(colour: str) -> None:
    # Initials are small (8 to 14px), so every default colour must reach the
    # 4.5:1 normal-text minimum with the text colour it gets.
    assert contrast_ratio(readable_text_on(colour), colour) >= 4.5, colour
