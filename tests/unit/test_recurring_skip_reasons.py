"""The text of a skip's reason: translatable for the web page, codes for agents."""

from __future__ import annotations

import pytest

from specivo.models.recurrence_exception import RecurrenceException
from specivo.services.recurring_skip_reasons import skip_reason_label, skip_reason_text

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
    # A pair the checks refuse (or a future code) falls back to a generic text.
    ("on_behalf_of_inactive", "add_issues", "Skipped by the generator", "on_behalf_of_inactive, missing add_issues"),
]


@pytest.mark.parametrize(("reason", "permission", "label", "text"), _CASES)
def test_reason_texts(reason: str | None, permission: str | None, label: str, text: str) -> None:
    skip = RecurrenceException(kind="skip", reason=reason, missing_permission=permission)

    assert str(skip_reason_label(skip)) == label
    assert skip_reason_text(skip) == text
