"""Which skip reason a generator refusal records, and when a take-over is offered first."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from specivo.services.acting_principal import _refusal_key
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
        (["template_status_not_allowed"], True),
        (["on_behalf_of_inactive"], True),
    ],
)
def test_a_take_over_is_suggested_for_a_refusal_the_caller_may_see(reasons: list, suggested: bool) -> None:
    assert take_over_suggested([SkipView(_AT, reason, None) for reason in reasons]) is suggested


def test_only_a_refusal_recorded_after_the_last_save_suggests_a_take_over() -> None:
    """A refusal from before a take-over or an edit was about the author or writer of then."""
    saved = datetime(2026, 1, 2, 9, 0, tzinfo=UTC)
    before = SkipView(_AT, "author_not_permitted", "add_issues", recorded_at=saved - timedelta(hours=1))
    after = SkipView(_AT, "author_not_permitted", "add_issues", recorded_at=saved + timedelta(hours=1))
    assert take_over_suggested([before], since=saved) is False
    assert take_over_suggested([before, after], since=saved) is True
    assert take_over_suggested([before]) is True  # no save to compare with


def test_a_refusal_under_another_author_or_writer_is_throttled_apart() -> None:
    agent = SimpleNamespace(id=7)
    principal = SimpleNamespace(api_key_id=3)
    resource = ("recurring_pattern", 11)

    def key(**described: object) -> str:
        return _refusal_key("on_behalf_of_refused", agent, principal, "add_issues", 5, "c", resource, described)  # type: ignore[arg-type]

    first = key(author_id=1, via="author")
    assert key(author_id=1, via="author") == first
    assert key(author_id=2, via="author") != first
    assert key(author_id=1, via="last_writer") != first
