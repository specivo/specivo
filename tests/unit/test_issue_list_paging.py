"""The issue list's sort grammar and its opaque keyset cursor (no database)."""

from __future__ import annotations

import base64
import json
from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest

from specivo.core.exceptions import ValidationError
from specivo.services.issue_list_paging import (
    IssuePage,
    after_cursor,
    count_limit,
    decode_cursor,
    encode_cursor,
    sort_keys,
)

pytestmark = pytest.mark.unit


def _issue(**values: object) -> SimpleNamespace:
    base = {
        "id": 7,
        "created_at": datetime(2026, 3, 1, 12, 30, 15, 123456, tzinfo=UTC),
        "updated_at": datetime(2026, 3, 2, tzinfo=UTC),
        "subject": "Fix the export",
        "priority_id": 2,
        "assigned_to_id": None,
        "due_date": date(2026, 4, 1),
    }
    return SimpleNamespace(**{**base, **values})


def _raw(payload: object) -> str:
    return base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")


def test_sort_keys_end_with_the_id_and_skip_unknown_and_repeated_fields() -> None:
    assert [k.text() for k in sort_keys("")] == ["created_at:desc", "id:asc"]
    assert [k.text() for k in sort_keys("salary:desc, PRIORITY_ID : DESC ,priority_id:asc")] == [
        "priority_id:desc",
        "id:asc",
    ]
    # A sort naming the id needs no tie-breaker.
    assert [k.text() for k in sort_keys("id:desc")] == ["id:desc"]
    assert [k.text() for k in sort_keys("subject:sideways")] == ["subject:asc", "id:asc"]


@pytest.mark.parametrize(
    "sort",
    ["", "created_at:asc", "subject:desc,id:desc", "assigned_to_id:asc", "due_date:desc", "updated_at:desc"],
)
def test_a_cursor_round_trips_its_values(sort: str) -> None:
    issue = _issue()
    values = decode_cursor(sort, encode_cursor(sort, issue))
    assert values == [getattr(issue, key.name) for key in sort_keys(sort)]


def test_a_cursor_is_bound_to_its_sort() -> None:
    cursor = encode_cursor("created_at:desc", _issue())
    # The same sort written differently is the same sort.
    assert decode_cursor(" CREATED_AT:DESC ", cursor)
    with pytest.raises(ValidationError):
        decode_cursor("created_at:asc", cursor)


@pytest.mark.parametrize(
    "cursor",
    [
        "not base64 !",
        _raw([1, 2]),
        _raw({"s": "created_at:desc,id:asc", "v": ["2026-03-01T12:30:15+00:00"]}),
        _raw({"s": "created_at:desc,id:asc", "v": ["2026-03-01T12:30:15", 1]}),  # no time zone
        _raw({"s": "created_at:desc,id:asc", "v": [None, 1]}),  # created_at is never NULL
        _raw({"s": "created_at:desc,id:asc", "v": ["2026-03-01T12:30:15+00:00", "1"]}),
        _raw({"s": "created_at:desc,id:asc", "v": ["2026-03-01T12:30:15+00:00", True]}),
        _raw({"s": "created_at:desc,id:asc", "v": ["2026-03-01T12:30:15+00:00", 2**40]}),
        "A" * 16385,
        # Moments next to datetime.min and max that overflow when turned into UTC.
        _raw({"s": "created_at:desc,id:asc", "v": ["0001-01-01T00:00:00+05:00", 1]}),
        _raw({"s": "created_at:desc,id:asc", "v": ["9999-12-31T23:59:59-05:00", 1]}),
    ],
)
def test_a_cursor_that_was_not_made_by_the_list_is_a_422(cursor: str) -> None:
    with pytest.raises(ValidationError) as caught:
        decode_cursor("created_at:desc", cursor)
    assert caught.value.status_code == 422


# A NUL PostgreSQL cannot hold, and a lone surrogate the driver cannot encode.
@pytest.mark.parametrize("subject", ["a\u0000b", "\ud800"])
def test_a_subject_postgresql_cannot_take_is_a_422(subject: str) -> None:
    raw = json.dumps({"s": "subject:asc,id:asc", "v": [subject, 1]}).encode()  # ensure_ascii keeps the escapes
    cursor = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    with pytest.raises(ValidationError) as caught:
        decode_cursor("subject:asc", cursor)
    assert caught.value.status_code == 422


def test_the_longest_cursor_the_list_makes_is_accepted() -> None:
    # The worst case: a subject of 1024 control characters (six JSON bytes each) and every other sort value.
    sort = "subject:asc,created_at:desc,updated_at:desc,due_date:asc,priority_id:desc,status_id:asc,tracker_id:asc"
    sort += ",assigned_to_id:asc,done_ratio:asc"
    issue = _issue(subject="\x01" * 1024, status_id=2**31 - 1, tracker_id=2**31 - 1, done_ratio=100)
    cursor = encode_cursor(sort, issue)
    assert len(cursor) > 8192
    assert decode_cursor(sort, cursor)[0] == "\x01" * 1024


def test_a_cursor_time_comes_back_in_utc() -> None:
    raw = _raw({"s": "created_at:desc,id:asc", "v": ["2026-03-01T19:30:00+07:00", 1]})
    assert decode_cursor("created_at:desc", raw)[0] == datetime(2026, 3, 1, 12, 30, tzinfo=UTC)


def test_a_nullable_sort_value_travels_as_null() -> None:
    cursor = encode_cursor("assigned_to_id:asc", _issue(assigned_to_id=None))
    assert decode_cursor("assigned_to_id:asc", cursor) == [None, 7]


def test_after_cursor_follows_the_null_order() -> None:
    # Ascending: NULLs are last, so nothing follows a NULL but larger ids among the NULLs.
    sql = str(after_cursor("assigned_to_id:asc", [None, 7]).compile(compile_kwargs={"literal_binds": True}))
    assert "issues.assigned_to_id IS NULL AND issues.id > 7" in sql
    # Descending: NULLs are first, so every non-NULL value follows them.
    sql = str(after_cursor("assigned_to_id:desc", [None, 7]).compile(compile_kwargs={"literal_binds": True}))
    assert "issues.assigned_to_id IS NOT NULL" in sql
    # The first column's bound stands alone, for the index range.
    sql = str(after_cursor("", [datetime(2026, 1, 1, tzinfo=UTC), 7]).compile())
    assert sql.startswith("issues.created_at <= ")


def test_count_limit_and_the_total_label(monkeypatch: pytest.MonkeyPatch) -> None:
    from specivo.core import constants

    monkeypatch.setattr(constants, "ISSUE_LIST_COUNT_CAP", 1000)
    assert count_limit(0, 25) == 1000
    assert count_limit(990, 25) == 1015
    assert IssuePage(items=[], total=1001, total_is_lower_bound=True).total_label == "1000+"
    assert IssuePage(items=[], total=12).total_label == "12"
