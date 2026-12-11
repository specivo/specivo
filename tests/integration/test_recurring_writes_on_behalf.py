"""Recurring pattern writes over REST by an agent acting for a person (world: ``on_behalf_recurring_world``).

An agent never exceeds the person it acts for: create, update, delete, skip,
override and split refuse a service account whose person lacks
``manage_recurring_tasks`` in the project (``for_priya``: no access;
``for_dana``: no permission) with an audit row and nothing stored: 403
``on_behalf_of_not_permitted`` for ``for_dana``, and for ``for_priya`` the 404 of
a missing project (an agent reaches only the projects its person reaches). An agent for a member (``for_alex``) and an
autonomous agent (``loner``) work as before. An override's assignee is
checked against the caller.
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.journal import Journal
from specivo.services.auth_service import _make_access_token
from specivo.services.recurring_pattern_service import RecurringPatternService
from tests.integration.on_behalf_recurring_world import (
    DTSTART,
    REFUSED,
    World,
    build_world,
    exceptions_of,
    issues_of,
    pattern_body,
    pattern_count,
    refusals,
    stored_pattern,
)
from tests.integration.on_behalf_rest import OUT_OF_REACH, audited_permissions, hidden

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

BARRED = ("for_priya", "for_dana")
ALLOWED = ("for_alex", "loner")


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "ORW")


async def _send(client: AsyncClient, w: World, who: str, method: str, url: str, body: Any = None) -> Response:
    token = w.keys[who] if who in w.keys else _make_access_token(w.user(who), get_settings())
    return await client.request(method, f"/api/v1{url}", json=body, headers={"Authorization": f"Bearer {token}"})


def _base(w: World) -> str:
    return f"/projects/{w.home.key}/recurring-patterns"


async def _audited(db: AsyncSession, w: World, who: str) -> None:
    rows = await refusals(db, w.user(who))
    assert rows and rows[0].details["reason"] == REFUSED
    assert rows[0].details["on_behalf_of"] == w.user(who.removeprefix("for_")).id
    assert rows[0].permission in audited_permissions(who, "manage_recurring_tasks")
    assert rows[0].project_id == w.home.id


def _refused(resp: Response) -> None:
    assert resp.status_code == 403, resp.text
    assert resp.json()["errors"][0]["code"] == REFUSED, resp.text


def _refused_as(who: str, resp: Response) -> None:
    """:func:`_refused`, or for an agent whose person cannot reach ``home`` the audited 404 of a missing project."""
    if who in OUT_OF_REACH:
        hidden(resp)
    else:
        _refused(resp)


# ---------------------------------------------------------------------------
# Refused for a person without access or permission: nothing stored
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("who", BARRED)
async def test_create_is_refused(client: AsyncClient, db_session: AsyncSession, world: World, who: str) -> None:
    w = world
    before = await pattern_count(db_session, w.home)
    _refused_as(who, await _send(client, w, who, "POST", f"{_base(w)}/", pattern_body(w, "By agent")))
    assert await pattern_count(db_session, w.home) == before
    await _audited(db_session, w, who)


@pytest.mark.parametrize("who", BARRED)
async def test_update_is_refused(client: AsyncClient, db_session: AsyncSession, world: World, who: str) -> None:
    w = world
    pattern = await stored_pattern(db_session, w.pattern_id)
    assert pattern is not None
    body = {"name": "Renamed", "enabled": False, "lock_version": pattern.lock_version}
    _refused_as(who, await _send(client, w, who, "PATCH", f"{_base(w)}/{w.pattern_id}/", body))
    stored = await stored_pattern(db_session, w.pattern_id)
    assert stored is not None and stored.name == "Daily check" and stored.enabled
    await _audited(db_session, w, who)


@pytest.mark.parametrize("who", BARRED)
async def test_delete_is_refused(client: AsyncClient, db_session: AsyncSession, world: World, who: str) -> None:
    w = world
    _refused_as(who, await _send(client, w, who, "DELETE", f"{_base(w)}/{w.pattern_id}/"))
    assert await stored_pattern(db_session, w.pattern_id) is not None
    await _audited(db_session, w, who)


@pytest.mark.parametrize("who", BARRED)
async def test_skip_is_refused(client: AsyncClient, db_session: AsyncSession, world: World, who: str) -> None:
    w = world
    body = {"occurrence_at": DTSTART.isoformat()}
    _refused_as(who, await _send(client, w, who, "POST", f"{_base(w)}/{w.pattern_id}/skip/", body))
    assert await exceptions_of(db_session, w.pattern_id) == []
    await _audited(db_session, w, who)


@pytest.mark.parametrize("who", BARRED)
async def test_override_is_refused(client: AsyncClient, db_session: AsyncSession, world: World, who: str) -> None:
    w = world
    body = {"occurrence_at": DTSTART.isoformat(), "payload": {"subject": "Changed"}}
    _refused_as(who, await _send(client, w, who, "POST", f"{_base(w)}/{w.pattern_id}/override/", body))
    assert await exceptions_of(db_session, w.pattern_id) == []
    await _audited(db_session, w, who)


@pytest.mark.parametrize("who", BARRED)
async def test_split_is_refused(client: AsyncClient, db_session: AsyncSession, world: World, who: str) -> None:
    w = world
    boundary = DTSTART.replace(day=10)
    body = {"occurrence_at": boundary.isoformat(), "new_pattern": pattern_body(w, "Split")}
    _refused_as(who, await _send(client, w, who, "POST", f"{_base(w)}/{w.pattern_id}/split/", body))
    stored = await stored_pattern(db_session, w.pattern_id)
    assert stored is not None and stored.until is None
    assert await pattern_count(db_session, w.home) == 1
    await _audited(db_session, w, who)


# ---------------------------------------------------------------------------
# An agent for a member and an autonomous agent keep working
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("who", ALLOWED)
async def test_every_write_works_for_an_agent_of_a_member_and_an_autonomous_one(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    resp = await _send(client, w, who, "POST", f"{_base(w)}/", pattern_body(w, f"By {who}"))
    assert resp.status_code == 201, resp.text
    pattern_id = resp.json()["id"]
    created = await stored_pattern(db_session, pattern_id)
    assert created is not None and created.author_id == w.user(who).id

    resp = await _send(
        client, w, who, "PATCH", f"{_base(w)}/{pattern_id}/", {"name": "Renamed", "lock_version": created.lock_version}
    )
    assert resp.status_code == 200, resp.text
    stored = await stored_pattern(db_session, pattern_id)
    assert stored is not None and stored.name == "Renamed"

    first, second = DTSTART.isoformat(), DTSTART.replace(day=2).isoformat()
    resp = await _send(client, w, who, "POST", f"{_base(w)}/{pattern_id}/skip/", {"occurrence_at": first})
    assert resp.status_code == 200, resp.text
    body = {"occurrence_at": second, "payload": {"subject": "Special"}}
    resp = await _send(client, w, who, "POST", f"{_base(w)}/{pattern_id}/override/", body)
    assert resp.status_code == 200, resp.text
    kinds = [(e.kind, e.reason) for e in await exceptions_of(db_session, pattern_id)]
    assert kinds == [("skip", None), ("override", None)]

    split = {"occurrence_at": DTSTART.replace(day=10).isoformat(), "new_pattern": pattern_body(w, "Split")}
    resp = await _send(client, w, who, "POST", f"{_base(w)}/{pattern_id}/split/", split)
    assert resp.status_code == 201, resp.text
    new = await stored_pattern(db_session, resp.json()["id"])
    assert new is not None and new.project_id == w.home.id

    resp = await _send(client, w, who, "DELETE", f"{_base(w)}/{pattern_id}/")
    assert resp.status_code == 204, resp.text
    assert await stored_pattern(db_session, pattern_id) is None
    assert await refusals(db_session, w.user(who)) == []


# ---------------------------------------------------------------------------
# An override's assignee is judged for the caller
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case", ["non_member", "locked_member"])
async def test_override_naming_an_unassignable_user_is_refused(
    client: AsyncClient, db_session: AsyncSession, world: World, case: str
) -> None:
    w = world
    if case == "locked_member":
        target = w.user("dana")
        target.status = "locked"
        await db_session.commit()
    else:
        target = w.user("priya")  # not a member of home
    body = {"occurrence_at": DTSTART.isoformat(), "payload": {"assigned_to_id": target.id}}
    resp = await _send(client, w, "alex", "POST", f"{_base(w)}/{w.pattern_id}/override/", body)
    assert resp.status_code == 422, resp.text
    assert await exceptions_of(db_session, w.pattern_id) == []


async def test_override_of_a_generated_issue_is_applied_as_the_caller(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    pattern = await stored_pattern(db_session, w.pattern_id)
    assert pattern is not None
    await RecurringPatternService().materialize(db_session, pattern, DTSTART)
    await db_session.commit()
    issue = (await issues_of(db_session, w.pattern_id))[0]
    assert issue.original_occurrence_at == DTSTART

    body = {"occurrence_at": DTSTART.isoformat(), "payload": {"subject": "Moved", "assigned_to_id": w.user("dana").id}}
    resp = await _send(client, w, "for_alex", "POST", f"{_base(w)}/{w.pattern_id}/override/", body)
    assert resp.status_code == 200, resp.text

    updated = (await issues_of(db_session, w.pattern_id))[0]
    assert updated.id == issue.id and updated.subject == "Moved" and updated.assigned_to_id == w.user("dana").id
    journals = list(
        await db_session.scalars(select(Journal).where(Journal.issue_id == issue.id).order_by(Journal.id.desc()))
    )
    assert journals[0].user_id == w.user("for_alex").id
    assert journals[0].on_behalf_of_id == w.user("alex").id


# ---------------------------------------------------------------------------
# A skip that removes a generated issue is a deletion by the caller
# ---------------------------------------------------------------------------


async def _generated(db: AsyncSession, w: World) -> int:
    """Generate the pattern's first issues; the id of the one at :data:`DTSTART`."""
    pattern = await stored_pattern(db, w.pattern_id)
    assert pattern is not None
    await RecurringPatternService().materialize(db, pattern, DTSTART)
    await db.commit()
    issue = (await issues_of(db, w.pattern_id))[0]
    assert issue.original_occurrence_at == DTSTART
    return issue.id


async def test_skip_removing_an_issue_is_refused_when_the_person_may_not_delete_issues(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    issue_id = await _generated(db_session, w)
    body = {"occurrence_at": DTSTART.isoformat()}
    _refused(await _send(client, w, "for_sam", "POST", f"{_base(w)}/{w.pattern_id}/skip/", body))
    assert issue_id in [i.id for i in await issues_of(db_session, w.pattern_id)]
    assert await exceptions_of(db_session, w.pattern_id) == []
    rows = await refusals(db_session, w.user("for_sam"))
    assert rows and rows[0].permission == "delete_issues" and rows[0].details["on_behalf_of"] == w.user("sam").id


async def test_skip_removes_the_issue_for_an_agent_whose_person_may_delete_it(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    issue_id = await _generated(db_session, w)
    body = {"occurrence_at": DTSTART.isoformat()}
    resp = await _send(client, w, "for_alex", "POST", f"{_base(w)}/{w.pattern_id}/skip/", body)
    assert resp.status_code == 200, resp.text
    assert issue_id not in [i.id for i in await issues_of(db_session, w.pattern_id)]
    assert [(e.kind, e.materialized_issue_id) for e in await exceptions_of(db_session, w.pattern_id)] == [
        ("skip", None)
    ]
