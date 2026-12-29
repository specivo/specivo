"""The notification kind colours reach 3:1 against the card background (tokens.css).

The kinds are also told apart by their icon and a filled or outlined marker,
so colour is never the only cue; this keeps the colour itself legible as a
marker and as the label text of the kind pill on the notifications page.
The app has one (light) theme; a dark theme would add its values here.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytestmark = [pytest.mark.unit]

TOKENS = Path(__file__).resolve().parents[2] / "frontend" / "css" / "tokens.css"
KINDS = ("mention", "assignment", "comment", "status", "change", "conversation", "system")


def _hex(name: str) -> str:
    match = re.search(rf"--{re.escape(name)}:\s*(#[0-9A-Fa-f]{{6}})\s*;", TOKENS.read_text(encoding="utf-8"))
    assert match, f"--{name} is not a #rrggbb token"
    return match.group(1)


def _luminance(colour: str) -> float:
    def channel(c: int) -> float:
        s = c / 255
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    r, g, b = (int(colour[i : i + 2], 16) for i in (1, 3, 5))
    return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b)


def contrast(a: str, b: str) -> float:
    la, lb = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


@pytest.mark.parametrize("kind", KINDS)
def test_kind_colour_against_the_card_and_white_text_on_it(kind: str) -> None:
    colour = _hex(f"sp-notif-{kind}")
    surface = _hex("sp-bg-surface")
    assert contrast(colour, surface) >= 3.0, (kind, round(contrast(colour, surface), 2))
    # Direct kinds are filled with white icon and label text.
    assert contrast(colour, "#FFFFFF") >= 4.5, (kind, round(contrast(colour, "#FFFFFF"), 2))
