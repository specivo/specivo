"""The text of a skip's reason: translatable for the web page, codes for agents."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from specivo.models.recurrence_exception import RecurrenceException
from specivo.services.recurring_skip_reasons import (
    GENERIC_REASON,
    SkipView,
    skip_reason_label,
    skip_reason_text,
    skip_views,
)

_AT = datetime(2026, 1, 1, 9, 0, tzinfo=UTC)

pytestmark = pytest.mark.unit

_CASES = [
    (None, None, "Skipped by a person or agent", "saved"),
    ("on_behalf_of_inactive", None, "The person the agent works for is not active", "on_behalf_of_inactive"),
    (
        "on_behalf_of_not_permitted",
        "add_issues",
        "The person the agent works for may not add issues",
        "on_behalf_of_not_permitted, missing add_issues",
    ),
    (
        "on_behalf_of_not_permitted",
        "set_issues_private",
        "The person the agent works for may not make issues private",
        "on_behalf_of_not_permitted, missing set_issues_private",
    ),
    (
        "on_behalf_of_not_permitted",
        None,
        "The person the agent works for lacks a permission",
        "on_behalf_of_not_permitted",
    ),
    (
        "on_behalf_of_reassigned",
        None,
        "The agent now works for another person than the one it saved the pattern for",
        "on_behalf_of_reassigned",
    ),
    (
        "last_writer_inactive",
        None,
        "The person the agent that saved the pattern last works for is not active",
        "last_writer_inactive",
    ),
    (
        "last_writer_not_permitted",
        "add_issues",
        "The person the agent that saved the pattern last works for may not add issues",
        "last_writer_not_permitted, missing add_issues",
    ),
    (
        "last_writer_reassigned",
        None,
        "The agent that saved the pattern last now works for another person than the one it saved it for",
        "last_writer_reassigned",
    ),
    ("author_inactive", None, "The pattern's author is not active", "author_inactive"),
    (
        "author_not_permitted",
        "add_issues",
        "The pattern's author may not add issues",
        "author_not_permitted, missing add_issues",
    ),
    (
        "author_not_permitted",
        "set_issues_private",
        "The pattern's author may not make issues private",
        "author_not_permitted, missing set_issues_private",
    ),
    ("author_not_permitted", None, "The pattern's author lacks a permission", "author_not_permitted"),
    # A pair the checks refuse (or a future code) falls back to a generic text.
    ("on_behalf_of_inactive", "add_issues", "Skipped by the generator", "on_behalf_of_inactive, missing add_issues"),
]


@pytest.mark.parametrize(("reason", "permission", "label", "text"), _CASES)
def test_reason_texts(reason: str | None, permission: str | None, label: str, text: str) -> None:
    skip = SkipView(_AT, reason, permission)

    assert str(skip_reason_label(skip)) == label
    assert skip_reason_text(skip) == text


def test_a_caller_without_the_detail_sees_only_that_the_generator_skipped() -> None:
    saved = RecurrenceException(occurrence_at=_AT, kind="skip", reason=None, missing_permission=None)
    refused = RecurrenceException(
        occurrence_at=_AT, kind="skip", reason="on_behalf_of_not_permitted", missing_permission="add_issues"
    )

    plain = skip_views([saved, refused], detailed=False)
    assert plain == [SkipView(_AT, None, None), SkipView(_AT, GENERIC_REASON, None)]
    assert [str(skip_reason_label(v)) for v in plain] == ["Skipped by a person or agent", "Skipped by the generator"]
    assert [skip_reason_text(v) for v in plain] == ["saved", "generator"]
    assert skip_views([refused], detailed=True) == [SkipView(_AT, "on_behalf_of_not_permitted", "add_issues")]
