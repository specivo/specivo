"""Which skip reason a generator refusal records, and when a take-over is offered first."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from specivo.services.recurring_refusal import VIA_LAST_WRITER, Refusal
from specivo.services.recurring_skip_reasons import GENERIC_REASON, SkipView, take_over_suggested

pytestmark = pytest.mark.unit

_AT = datetime(2026, 1, 1, 9, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("code", "via", "reason"),
    [
        ("on_behalf_of_not_permitted", "author", "on_behalf_of_not_permitted"),
        ("on_behalf_of_inactive", "author", "on_behalf_of_inactive"),
        ("on_behalf_of_reassigned", "author", "on_behalf_of_reassigned"),
        ("on_behalf_of_not_permitted", VIA_LAST_WRITER, "last_writer_not_permitted"),
        ("on_behalf_of_inactive", VIA_LAST_WRITER, "last_writer_inactive"),
        ("on_behalf_of_reassigned", VIA_LAST_WRITER, "last_writer_reassigned"),
        ("author_inactive", "author", "author_inactive"),
    ],
)
def test_the_last_writers_refusal_records_its_own_reason(code: str, via: str, reason: str) -> None:
    refusal = Refusal(code, via=via)
    assert refusal.skip_reason == reason
    # The audit row and the missing permission keep the agent's own code.
    assert refusal.code == code


def test_a_last_writers_missing_permission_is_kept() -> None:
    assert Refusal("on_behalf_of_not_permitted", via=VIA_LAST_WRITER).missing_permission == "add_issues"


@pytest.mark.parametrize(
    ("reasons", "suggested"),
    [
        ([], False),
        ([None], False),
        ([GENERIC_REASON], False),
        ([None, "author_not_permitted"], True),
        (["last_writer_reassigned"], True),
        (["on_behalf_of_inactive"], True),
    ],
)
def test_a_take_over_is_suggested_for_a_refusal_the_caller_may_see(reasons: list, suggested: bool) -> None:
    assert take_over_suggested([SkipView(_AT, reason, None) for reason in reasons]) is suggested
