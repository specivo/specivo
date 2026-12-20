"""The audit export feed's pure parts: the projection of details and the cursor."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from specivo.core.exceptions import ValidationError
from specivo.services.audit_export import Cursor, Profile, project_details

pytestmark = pytest.mark.unit


def test_projection_is_top_level_and_keeps_ids() -> None:
    details = {"query": "x", "issue_id": 4, "reason": "last_active_admin", "fields": ["title"]}
    assert project_details(details, Profile.SECURITY) == {
        "issue_id": 4,
        "reason": "last_active_admin",
        "fields": ["title"],
    }
    assert project_details(None, Profile.FULL) == {}


def test_cursor_round_trip() -> None:
    cursor = Cursor(datetime(2026, 12, 20, 10, 0, tzinfo=UTC), 42)
    assert Cursor.decode(cursor.encode()) == cursor


@pytest.mark.parametrize("value", ["", "x", "djJ8bm90LWEtdGltZXwx", "djF8MjAyNi0xMi0yMFQxMDowMDowMHww"])
def test_foreign_cursors_are_refused(value: str) -> None:
    with pytest.raises(ValidationError):
        Cursor.decode(value)
