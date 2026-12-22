"""The audit export feed's pure parts: the projection of details and the cursor."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from specivo.core.exceptions import ValidationError
from specivo.services.audit_export import Cursor, Profile, project_details

pytestmark = pytest.mark.unit


def test_projection_keeps_ids_and_field_names() -> None:
    details = {"query": "x", "issue_id": 4, "reason": "last_active_admin", "fields": ["title"]}
    assert project_details(details, Profile.SECURITY) == {
        "issue_id": 4,
        "reason": "last_active_admin",
        "fields": ["title"],
    }
    assert project_details(None, Profile.FULL) == {}


def test_projection_drops_text_at_any_depth() -> None:
    details = {
        "page_id": 9,
        "changes": {"title": {"old": "Plan A", "new": "Plan B"}, "parent_id": {"old": 1, "new": 2}},
        "items": [{"name": "Payroll", "id": 3}],
        "new_email": "someone@example.com",
    }
    assert project_details(details, Profile.SECURITY) == {
        "page_id": 9,
        "changes": {"parent_id": {"old": 1, "new": 2}},
        "items": [{"id": 3}],
    }
    assert project_details(details, Profile.FULL) == details


def test_cursor_round_trip() -> None:
    cursor = Cursor(datetime(2026, 12, 20, 10, 0, tzinfo=UTC), 42)
    assert Cursor.decode(cursor.encode()) == cursor


@pytest.mark.parametrize("value", ["", "x", "djJ8bm90LWEtdGltZXwx", "djF8MjAyNi0xMi0yMFQxMDowMDowMHww"])
def test_foreign_cursors_are_refused(value: str) -> None:
    with pytest.raises(ValidationError):
        Cursor.decode(value)
