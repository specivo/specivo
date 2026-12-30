"""What a passage said before parts of it were hidden, put together to find copies of it."""

import pytest

from specivo.conversations.models.passage import PassageRedaction
from specivo.conversations.services.purge import _without_redactions

pytestmark = pytest.mark.unit


def _red(start: int | None, text: str | None) -> PassageRedaction:
    return PassageRedaction(start=start, end=None, text=text)


def test_the_spans_are_put_back_newest_first() -> None:
    # "the code 1234 is for gate 77": first the gate was hidden, then the code.
    text = "the code [redacted] is for gate [redacted]"
    found = _without_redactions(text, [_red(9, "1234"), _red(32, "77")])
    assert found == {"the code 1234 is for gate [redacted]", "the code 1234 is for gate 77"}


def test_a_span_around_an_earlier_one() -> None:
    found = _without_redactions("say [redacted] now", [_red(4, "it is [redacted] here"), _red(10, "77")])
    assert "say it is 77 here now" in found


def test_what_cannot_be_placed_is_left_out() -> None:
    assert _without_redactions("other words", [_red(3, "x"), _red(None, None), _red(500, "y")]) == set()
