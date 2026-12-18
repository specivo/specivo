"""Splits and edits of someone else's pattern (world: ``on_behalf_recurring_world``).

A split makes the caller the new series' author, so the new series is checked
for the caller (and, for an agent, its person) like any other; the original
series keeps its author. A plain update keeps the author and records the
caller as ``last_written_by_id``; when that is an agent working for a person
other than the author, each generation run also checks that person (reason
``on_behalf_of_*``, audited as the agent's ``on_behalf_of_refused``). A
person's or the author's next save moves the last writer to them and the extra
check goes away. Here ``sam`` is the author (``Q``) and ``for_alex`` the agent
working for ``alex`` (``P``). Over REST and the service; MCP in
``test_mcp_recurring_writes_on_behalf``.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.recurring_pattern import RecurringPattern
from specivo.models.role import Role
from specivo.services.auth_service import _make_access_token
from specivo.services.permission_service import clear_role_cache
from specivo.services.recurring_pattern_service import RecurringPatternService
from tests.integration.on_behalf_recurring_world import (
    DTSTART,
    REFUSED,
    World,
    build_world,
    exceptions_of,
    issues_of,
    join,
    leave,
    new_pattern,
    pattern_body,
    refusals,
    stored_pattern,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

#: The skip reasons of the last writer's refusals (the audit rows keep the ``on_behalf_of_*`` code).
LW_REFUSED = "last_writer_not_permitted"
LW_INACTIVE = "last_writer_inactive"

#: Two days and an hour after the first occurrence: three are due, the fourth is inside the one-day lead time.
NOW = DTSTART + timedelta(days=2, hours=1)
DUE = [DTSTART + timedelta(days=d) for d in range(3)]
AHEAD = DTSTART + timedelta(days=3)
#: Where the tests split a series: its third occurrence.
BOUNDARY = DTSTART + timedelta(days=2)

_service = RecurringPatternService()


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "RLW")


async def _send(client: AsyncClient, w: World, who: str, method: str, url: str, body: Any = None) -> Response:
    token = w.keys[who] if who in w.keys else _make_access_token(w.user(who), get_settings())
    url = f"/api/v1/projects/{w.home.key}/recurring-patterns/{url}"
    return await client.request(method, url, json=body, headers={"Authorization": f"Bearer {token}"})


async def _materialize(db: AsyncSession, pattern_id: int, now: datetime = NOW) -> int:
    pattern = await stored_pattern(db, pattern_id)
    assert pattern is not None
    created = await _service.materialize(db, pattern, now)
    await db.commit()
    return len(created)


async def _stored(db: AsyncSession, pattern_id: int) -> RecurringPattern:
    pattern = await stored_pattern(db, pattern_id)
    assert pattern is not None
    return pattern


async def _patch(client: AsyncClient, db: AsyncSession, w: World, who: str, pattern_id: int, **fields: Any) -> None:
    body = {**fields, "lock_version": (await _stored(db, pattern_id)).lock_version}
    resp = await _send(client, w, who, "PATCH", f"{pattern_id}/", body)
    assert resp.status_code == 200, resp.text


async def _split(client: AsyncClient, w: World, who: str, pattern_id: int) -> Response:
    body = {"occurrence_at": BOUNDARY.isoformat(), "new_pattern": pattern_body(w, "Split")}
    return await _send(client, w, who, "POST", f"{pattern_id}/split/", body)


async def _with_role(db: AsyncSession, w: World, who: str, name: str, permissions: list[str]) -> None:
    """Give *who* exactly one role in ``home``: *permissions*."""
    role = Role(name=f"RLW {name} {who}", permissions=permissions, builtin=0)
    db.add(role)
    await db.flush()
    await leave(db, w.user(who), w.home)
    await join(db, w.user(who), w.home, role)
    await db.commit()
    clear_role_cache(db)


def _skips(exceptions: list, reason: str, permission: str | None) -> list:
    return [(e.occurrence_at, e.kind, e.reason, e.missing_permission) for e in exceptions] == [
        (d, "skip", reason, permission) for d in DUE
    ]


# ---------------------------------------------------------------------------
# A split makes the caller the new series' author
# ---------------------------------------------------------------------------


async def test_an_agents_split_is_authored_by_the_agent_and_checked_for_its_person(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    original = await new_pattern(db_session, w, "sam", "By sam")
    resp = await _split(client, w, "for_alex", original.id)
    assert resp.status_code == 201, resp.text
    split_id = resp.json()["id"]
    assert (resp.json()["author_id"], resp.json()["last_written_by_id"]) == (w.user("for_alex").id,) * 2
    old = await _stored(db_session, original.id)
    assert (old.author_id, old.last_written_by_id) == (w.user("sam").id,) * 2

    await leave(db_session, w.user("alex"), w.home)

    # The new series is refused for alex: its due occurrence is skipped, the next one waits.
    assert await _materialize(db_session, split_id) == 0
    assert [(e.occurrence_at, e.reason, e.missing_permission) for e in await exceptions_of(db_session, split_id)] == [
        (BOUNDARY, REFUSED, "add_issues")
    ]
    [row] = await refusals(db_session, w.user("for_alex"))
    assert (row.permission, row.details["on_behalf_of"]) == ("add_issues", w.user("alex").id)

    # Sam's series up to the split is not affected.
    assert await _materialize(db_session, original.id) == 2
    issues = await issues_of(db_session, original.id)
    assert [(i.original_occurrence_at, i.author_id) for i in issues] == [(d, w.user("sam").id) for d in DUE[:2]]
    assert await exceptions_of(db_session, original.id) == []


async def test_a_persons_split_makes_them_the_author(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    original = await new_pattern(db_session, w, "sam", "By sam")
    resp = await _split(client, w, "alex", original.id)
    assert resp.status_code == 201, resp.text
    assert (resp.json()["author_id"], resp.json()["last_written_by_id"]) == (w.user("alex").id,) * 2

    assert await _materialize(db_session, resp.json()["id"]) == 2  # the boundary and the one ahead
    assert {i.author_id for i in await issues_of(db_session, resp.json()["id"])} == {w.user("alex").id}


async def test_a_split_needs_add_issues_for_the_caller(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    original = await new_pattern(db_session, w, "sam", "By sam")
    await _with_role(db_session, w, "alex", "Organizer", ["view_issues", "manage_recurring_tasks"])

    resp = await _split(client, w, "alex", original.id)
    assert resp.status_code == 403, resp.text
    resp = await _split(client, w, "for_alex", original.id)
    assert resp.status_code == 403, resp.text
    assert resp.json()["errors"][0]["code"] == REFUSED

    assert (await _stored(db_session, original.id)).until is None


# ---------------------------------------------------------------------------
# An update keeps the author and records the last writer
# ---------------------------------------------------------------------------


async def test_an_agents_update_keeps_the_author_and_checks_its_person_until_the_author_saves_again(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    pattern = await new_pattern(db_session, w, "sam", "By sam")
    await _patch(client, db_session, w, "for_alex", pattern.id, template_subject="Rewritten")
    stored = await _stored(db_session, pattern.id)
    assert (stored.author_id, stored.last_written_by_id) == (w.user("sam").id, w.user("for_alex").id)

    await leave(db_session, w.user("alex"), w.home)

    assert await _materialize(db_session, pattern.id) == 0
    assert await issues_of(db_session, pattern.id) == []
    assert _skips(await exceptions_of(db_session, pattern.id), LW_REFUSED, "add_issues")
    [row] = await refusals(db_session, w.user("for_alex"))
    assert (row.permission, row.project_id, row.details["reason"]) == ("add_issues", w.home.id, REFUSED)
    assert (row.resource_type, row.resource_id, row.details["via"]) == ("recurring_pattern", pattern.id, "last_writer")
    assert await refusals(db_session, w.user("sam")) == []

    # Sam saves the pattern again: sam is the last writer, the extra check goes away.
    await _patch(client, db_session, w, "sam", pattern.id, name="Checked by sam")
    assert (await _stored(db_session, pattern.id)).last_written_by_id == w.user("sam").id
    assert await _materialize(db_session, pattern.id) == 1
    [issue] = await issues_of(db_session, pattern.id)
    assert (issue.original_occurrence_at, issue.author_id, issue.subject) == (AHEAD, w.user("sam").id, "Rewritten")


async def test_an_inactive_person_of_the_last_writer_skips_with_its_reason(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    pattern = await new_pattern(db_session, w, "sam", "By sam")
    await _patch(client, db_session, w, "for_alex", pattern.id, name="Renamed")
    w.user("alex").status = "locked"
    await db_session.commit()

    assert await _materialize(db_session, pattern.id) == 0
    assert _skips(await exceptions_of(db_session, pattern.id), LW_INACTIVE, None)


async def test_the_last_writers_person_needs_set_issues_private_for_a_private_series(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """The agent may see the private series (assigned to it), and so may its person (an administrator then)."""
    w = world
    for who in ("sam", "alex"):
        await _with_role(db_session, w, who, "Owner", ["*"])
    agent_id = w.user("for_alex").id
    pattern = await new_pattern(db_session, w, "sam", "Hidden", is_private=True, template_assigned_to_id=agent_id)
    w.user("alex").is_admin = True
    await db_session.commit()
    await _patch(client, db_session, w, "for_alex", pattern.id, name="Renamed")
    w.user("alex").is_admin = False
    await db_session.commit()
    # Alex may still add issues, not make them private.
    await _with_role(db_session, w, "alex", "Adder", ["view_issues", "add_issues"])

    assert await _materialize(db_session, pattern.id) == 0
    assert _skips(await exceptions_of(db_session, pattern.id), LW_REFUSED, "set_issues_private")
    [row] = await refusals(db_session, w.user("for_alex"))
    assert row.permission == "set_issues_private"


async def test_a_deactivated_last_writer_agent_is_not_asked(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """Only the person counts: the agent being switched off does not stop the author's series."""
    w = world
    pattern = await new_pattern(db_session, w, "sam", "By sam")
    await _patch(client, db_session, w, "for_alex", pattern.id, name="Renamed")
    w.user("for_alex").status = "locked"
    await db_session.commit()

    assert await _materialize(db_session, pattern.id) == len(DUE) + 1
    assert await exceptions_of(db_session, pattern.id) == []


@pytest.mark.parametrize("who", ["alex", "loner"])
async def test_an_update_by_a_person_or_an_autonomous_agent_adds_no_check(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    pattern = await new_pattern(db_session, w, "sam", "By sam")
    await _patch(client, db_session, w, who, pattern.id, name="Renamed")
    stored = await _stored(db_session, pattern.id)
    assert (stored.author_id, stored.last_written_by_id) == (w.user("sam").id, w.user(who).id)
    await leave(db_session, w.user(who), w.home)

    assert await _materialize(db_session, pattern.id) == len(DUE) + 1
    assert await exceptions_of(db_session, pattern.id) == []


async def test_the_author_is_checked_before_the_last_writer(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    pattern = await new_pattern(db_session, w, "sam", "By sam")
    await _patch(client, db_session, w, "for_alex", pattern.id, name="Renamed")
    await leave(db_session, w.user("sam"), w.home)
    await leave(db_session, w.user("alex"), w.home)

    assert await _materialize(db_session, pattern.id) == 0
    assert {e.reason for e in await exceptions_of(db_session, pattern.id)} == {"author_not_permitted"}
    assert await refusals(db_session, w.user("for_alex")) == []


# ---------------------------------------------------------------------------
# Create and take-over set the last writer
# ---------------------------------------------------------------------------


async def test_create_and_take_over_set_the_last_writer(db_session: AsyncSession, world: World) -> None:
    w = world
    pattern = await _stored(db_session, w.pattern_id)
    assert pattern.last_written_by_id == w.user("alex").id

    await _service.take_over(db_session, pattern, w.user("for_alex"), lock_version=pattern.lock_version)
    await db_session.commit()
    stored = await _stored(db_session, w.pattern_id)
    assert (stored.author_id, stored.last_written_by_id) == (w.user("for_alex").id,) * 2


async def test_an_agent_writer_of_an_agents_pattern_is_checked_for_its_own_person(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """Author ``for_sam`` (sam keeps access), last writer ``for_alex`` (alex loses it): the writer is named."""
    w = world
    pattern = await new_pattern(db_session, w, "for_sam", "By for_sam")
    await _patch(client, db_session, w, "for_alex", pattern.id, name="Renamed")
    await leave(db_session, w.user("alex"), w.home)

    assert await _materialize(db_session, pattern.id) == 0
    assert _skips(await exceptions_of(db_session, pattern.id), LW_REFUSED, "add_issues")
    [row] = await refusals(db_session, w.user("for_alex"))
    assert row.details["on_behalf_of"] == w.user("alex").id
    assert await refusals(db_session, w.user("for_sam")) == []


async def test_taking_over_ones_own_pattern_keeps_the_last_writer(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    pattern = await new_pattern(db_session, w, "sam", "By sam")
    await _patch(client, db_session, w, "for_alex", pattern.id, name="Renamed")
    stored = await _stored(db_session, pattern.id)
    await _service.take_over(db_session, stored, w.user("sam"), lock_version=stored.lock_version)
    await db_session.commit()
    assert (await _stored(db_session, pattern.id)).last_written_by_id == w.user("for_alex").id


async def test_an_agents_override_makes_it_the_last_writer(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    pattern = await new_pattern(db_session, w, "sam", "By sam")
    body = {"occurrence_at": AHEAD.isoformat(), "payload": {"subject": "Agent text"}}
    resp = await _send(client, w, "for_alex", "POST", f"{pattern.id}/override/", body)
    assert resp.status_code in (200, 201), resp.text
    assert (await _stored(db_session, pattern.id)).last_written_by_id == w.user("for_alex").id

    await leave(db_session, w.user("alex"), w.home)
    assert await _materialize(db_session, pattern.id) == 0
    assert await issues_of(db_session, pattern.id) == []
