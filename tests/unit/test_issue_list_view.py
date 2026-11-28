"""Which view the issue list opens in: the URL, else the saved choice, else List."""

from __future__ import annotations

import pytest

from specivo.services.issue_list_filters import ISSUE_LIST_VIEW_PREFERENCE, issue_list_view_for

pytestmark = pytest.mark.unit


class _Reader:
    def __init__(self, *, anonymous: bool, preferences: dict | None) -> None:
        self.is_anonymous = anonymous
        self.preferences = preferences


@pytest.mark.parametrize(
    ("requested", "anonymous", "saved", "expected"),
    [
        ("board", False, "list", "board"),
        ("list", False, "board", "list"),
        (None, False, "board", "board"),
        (None, False, None, "list"),
        ("nope", False, "board", "board"),
        (None, False, "nope", "list"),
        (None, True, "board", "list"),
        ("board", True, None, "board"),
    ],
)
def test_issue_list_view_for(requested: str | None, anonymous: bool, saved: str | None, expected: str) -> None:
    reader = _Reader(anonymous=anonymous, preferences={ISSUE_LIST_VIEW_PREFERENCE: saved} if saved else {})
    assert issue_list_view_for(reader, requested) == expected  # type: ignore[arg-type]
