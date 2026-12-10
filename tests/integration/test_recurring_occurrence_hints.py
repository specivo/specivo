"""No hint that a hidden generated issue exists: occurrence skips and overrides, the pattern output, previews.

World: ``on_behalf_recurring_world``. The pattern's first issue is generated
as ``alex`` and made private: ``alex`` sees it, ``sam`` (manages recurring
tasks, default visibility) does not.

- A skip or override of an occurrence whose issue is hidden runs the same
  statements as one of an occurrence that has no issue.
- An agent that sees the issue while its person does not is treated as a
  caller who cannot see it (recorded, the issue left alone, no id back) and
  the refusal is audited, for a skip and an override alike.
- ``last_generated_occurrence_at`` is null for a reader who cannot see that
  issue, in the list and the single read.
- A preview that leaves generated occurrences out keeps one whose issue the
  reader cannot see.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.issue import Issue
from specivo.schemas.recurring_pattern import OccurrenceOverride
from specivo.services.auth_service import _make_access_token
from specivo.services.permission_service import clear_role_cache
from specivo.services.recurring_pattern_service import RecurringPatternService
from specivo.testing.sql_recorder import recorded_statements
from tests.integration.on_behalf_recurring_world import (
    DTSTART,
    REFUSED,
    World,
    build_world,
    exceptions_of,
    issues_of,
    refusals,
    stored_pattern,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_service = RecurringPatternService()
#: An occurrence the tests never generate.
_LATER = DTSTART + timedelta(days=20)


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "ORH")


def _headers(w: World, who: str) -> dict[str, str]:
    token = w.keys[who] if who in w.keys else _make_access_token(w.user(who), get_settings())
    return {"Authorization": f"Bearer {token}"}


def _base(w: World) -> str:
    return f"/api/v1/projects/{w.home.key}/recurring-patterns/"


async def _post(client: AsyncClient, w: World, who: str, path: str, body: Any) -> Response:
    return await client.post(f"{_base(w)}{w.pattern_id}/{path}/", json=body, headers=_headers(w, who))


async def _generated(db: AsyncSession, w: World, *, private: bool) -> Issue:
    pattern = await stored_pattern(db, w.pattern_id)
    assert pattern is not None
    await _service.materialize(db, pattern, DTSTART)
    issue = next(i for i in await issues_of(db, w.pattern_id) if i.original_occurrence_at == DTSTART)
    issue.is_private = private
    await db.commit()
    return issue


async def _statements(db: AsyncSession, w: World, op: str, occurrence_at: Any) -> list[str]:
    """The statements *op* (``skip`` or ``override``) runs for ``sam`` at *occurrence_at*, from a cold role cache."""
    pattern = await stored_pattern(db, w.pattern_id)
    assert pattern is not None
    # An override records its writer: start each run from another one, so both runs write it.
    pattern.last_written_by_id = w.user("alex").id
    await db.commit()
    sam = w.user("sam")
    clear_role_cache(db)
    with recorded_statements(db) as statements:
        if op == "skip":
            change = await _service.skip_occurrence(db, pattern, occurrence_at, sam)
        else:
            change = await _service.override_occurrence(
                db, pattern, occurrence_at, OccurrenceOverride(subject="Changed"), sam
            )
    assert change.issue_id is None
    await db.commit()
    return statements


# ---------------------------------------------------------------------------
# Timing: "no issue" and "hidden issue" cost the same
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("op", ["skip", "override"])
async def test_a_hidden_issue_takes_the_same_statements_as_none(
    db_session: AsyncSession, world: World, op: str
) -> None:
    w = world
    await _generated(db_session, w, private=True)
    hidden = await _statements(db_session, w, op, DTSTART)
    none = await _statements(db_session, w, op, _LATER)
    assert hidden == none
    # The hidden issue is still there, untouched.
    assert DTSTART in [i.original_occurrence_at for i in await issues_of(db_session, w.pattern_id)]


# ---------------------------------------------------------------------------
# An agent that sees the issue while its person does not
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("op", "body", "permission"),
    [
        ("skip", {"occurrence_at": DTSTART.isoformat()}, "delete_issues"),
        ("override", {"occurrence_at": DTSTART.isoformat(), "payload": {"subject": "Changed"}}, "edit_issues"),
    ],
    ids=["skip", "override"],
)
async def test_an_agent_whose_person_cannot_see_the_issue_leaves_it_and_is_audited(
    client: AsyncClient, db_session: AsyncSession, world: World, op: str, body: dict, permission: str
) -> None:
    """``for_sam`` sees the private issue (assigned to it); ``sam`` does not: as for a caller who cannot see it."""
    w = world
    issue = await _generated(db_session, w, private=True)
    issue.assigned_to_id = w.user("for_sam").id
    await db_session.commit()

    resp = await _post(client, w, "for_sam", op, body)

    assert resp.status_code == 200, resp.text
    assert resp.json()["materialized_issue_id"] is None
    kept = next(i for i in await issues_of(db_session, w.pattern_id) if i.original_occurrence_at == DTSTART)
    assert kept.id == issue.id and kept.subject == issue.subject
    [exc] = await exceptions_of(db_session, w.pattern_id)
    assert (exc.kind, exc.materialized_issue_id) == (op, None)
    rows = await refusals(db_session, w.user("for_sam"))
    assert len(rows) == 1
    assert rows[0].permission == permission and rows[0].project_id == w.home.id
    assert rows[0].details["reason"] == REFUSED and rows[0].details["on_behalf_of"] == w.user("sam").id
    assert "issue_id" not in rows[0].details


async def test_an_agent_whose_person_sees_the_issue_acts_on_it(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    issue = await _generated(db_session, w, private=False)
    body = {"occurrence_at": DTSTART.isoformat(), "payload": {"subject": "Changed"}}
    resp = await _post(client, w, "for_alex", "override", body)
    assert resp.status_code == 200, resp.text
    assert resp.json()["materialized_issue_id"] == issue.id
    assert await refusals(db_session, w.user("for_alex")) == []


# ---------------------------------------------------------------------------
# last_generated_occurrence_at
# ---------------------------------------------------------------------------


async def _last_generated(client: AsyncClient, w: World, who: str) -> tuple[Any, Any]:
    one = await client.get(f"{_base(w)}{w.pattern_id}/", headers=_headers(w, who))
    listed = await client.get(_base(w), headers=_headers(w, who))
    assert one.status_code == 200 and listed.status_code == 200, (one.text, listed.text)
    [row] = [p for p in listed.json() if p["id"] == w.pattern_id]
    return one.json()["last_generated_occurrence_at"], row["last_generated_occurrence_at"]


async def test_last_generated_is_shown_only_to_who_sees_that_issue(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    await _generated(db_session, w, private=True)
    pattern = await stored_pattern(db_session, w.pattern_id)
    assert pattern is not None and pattern.last_generated_occurrence_at is not None
    latest = pattern.last_generated_occurrence_at
    issue = next(i for i in await issues_of(db_session, w.pattern_id) if i.original_occurrence_at == latest)
    issue.is_private = True
    await db_session.commit()

    seen = await _last_generated(client, w, "alex")
    assert all(value is not None and value.startswith(latest.date().isoformat()) for value in seen)
    assert await _last_generated(client, w, "sam") == (None, None)
    # An agent sees it only when its person does too.
    assert await _last_generated(client, w, "for_sam") == (None, None)

    issue.is_private = False
    await db_session.commit()
    assert None not in await _last_generated(client, w, "sam")


async def test_last_generated_of_a_deleted_issue_is_null(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    await _generated(db_session, w, private=False)
    for issue in await issues_of(db_session, w.pattern_id):
        await db_session.delete(issue)
    await db_session.commit()
    assert await _last_generated(client, w, "alex") == (None, None)


# ---------------------------------------------------------------------------
# Previews that leave generated occurrences out
# ---------------------------------------------------------------------------


async def test_a_preview_without_generated_occurrences_keeps_a_hidden_one(
    db_session: AsyncSession, world: World
) -> None:
    w = world
    await _generated(db_session, w, private=True)
    pattern = await stored_pattern(db_session, w.pattern_id)
    assert pattern is not None
    window = (DTSTART, DTSTART + timedelta(days=3))
    for_alex = await _service.upcoming_occurrences(db_session, pattern, *window, exclude_generated_for=w.user("alex"))
    for_sam = await _service.upcoming_occurrences(db_session, pattern, *window, exclude_generated_for=w.user("sam"))
    assert DTSTART not in for_alex
    assert DTSTART in for_sam
    assert DTSTART in await _service.upcoming_occurrences(db_session, pattern, *window)
