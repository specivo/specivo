"""A recurring pattern runs for the person each agent saved it for (world: ``on_behalf_recurring_world``).

A save records the person the author, and the last writer, worked for at that
moment (``author_person_id``, ``last_writer_person_id``). Generation acts for
that person (``issues.on_behalf_of_id``). While an agent now works for somebody
else, or for nobody, each due occurrence is skipped with
``on_behalf_of_reassigned`` and the agent's ``on_behalf_of_refused`` is
audited once per run, with its current person as ``works_for``. The series
resumes when the agent works for the recorded person again, when it saves the
pattern again, or when someone takes the series over; for a last writer, also
when the author saves it again.

Author path: ``for_alex`` saves a series for ``alex``, then works for ``sam``
(who may add issues in ``home``, so only the reassignment stops it). Last
writer path: ``sam`` authors, ``for_alex`` edits. Over the service and REST,
and the reason on the REST occurrence list and the web page; MCP in
``test_mcp_recurring_writes_on_behalf``.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.recurring_pattern import RecurringPattern
from specivo.models.security_audit import SecurityAuditLog
from specivo.services.auth_service import _make_access_token
from specivo.services.recurring_pattern_service import RecurringPatternService
from tests.integration.on_behalf_recurring_world import (
    DTSTART,
    REFUSED,
    World,
    build_world,
    exceptions_of,
    issues_of,
    new_pattern,
    refusals,
    stored_pattern,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

REASSIGNED = "on_behalf_of_reassigned"
LAST_WRITER_REASSIGNED = "last_writer_reassigned"
#: Two days and an hour after the first occurrence: three are due, the fourth is inside the one-day lead time.
NOW = DTSTART + timedelta(days=2, hours=1)
DUE = [DTSTART + timedelta(days=d) for d in range(3)]
AHEAD = DTSTART + timedelta(days=3)

_service = RecurringPatternService()


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "RPS")


def _token(w: World, who: str) -> str:
    return w.keys[who] if who in w.keys else _make_access_token(w.user(who), get_settings())


async def _send(client: AsyncClient, w: World, who: str, method: str, url: str, body: Any = None) -> Response:
    url = f"/api/v1/projects/{w.home.key}/recurring-patterns/{url}"
    return await client.request(method, url, json=body, headers={"Authorization": f"Bearer {_token(w, who)}"})


async def _stored(db: AsyncSession, pattern_id: int) -> RecurringPattern:
    pattern = await stored_pattern(db, pattern_id)
    assert pattern is not None
    return pattern


async def _materialize(db: AsyncSession, pattern_id: int, now: datetime = NOW) -> int:
    created = await _service.materialize(db, await _stored(db, pattern_id), now)
    await db.commit()
    return len(created)


async def _work_for(db: AsyncSession, w: World, agent: str, person: str | None) -> None:
    """An administrator makes *agent* work for *person* (None: for nobody)."""
    w.user(agent).works_for_id = w.user(person).id if person else None
    await db.commit()


async def _patch(client: AsyncClient, db: AsyncSession, w: World, who: str, pattern_id: int, **fields: Any) -> None:
    body = {**fields, "lock_version": (await _stored(db, pattern_id)).lock_version}
    resp = await _send(client, w, who, "PATCH", f"{pattern_id}/", body)
    assert resp.status_code == 200, resp.text


async def _override(client: AsyncClient, w: World, who: str, pattern_id: int) -> None:
    body = {"occurrence_at": AHEAD.isoformat(), "payload": {"subject": "Agent text"}}
    resp = await _send(client, w, who, "POST", f"{pattern_id}/override/", body)
    assert resp.status_code in (200, 201), resp.text


async def _resave(client: AsyncClient, db: AsyncSession, w: World, who: str, pattern_id: int, how: str) -> None:
    if how == "update":
        await _patch(client, db, w, who, pattern_id, name="Saved again")
    else:
        await _override(client, w, who, pattern_id)


def _reassigned_skips(exceptions: list, reason: str = REASSIGNED) -> bool:
    return [(e.occurrence_at, e.kind, e.reason, e.missing_permission) for e in exceptions] == [
        (d, "skip", reason, None) for d in DUE
    ]


async def _assert_resumed(db: AsyncSession, pattern_id: int, author: int, on_behalf_of: int | None) -> None:
    """The next run creates the one occurrence not skipped, written as *author* for *on_behalf_of*."""
    assert await _materialize(db, pattern_id) == 1
    [issue] = await issues_of(db, pattern_id)
    assert (issue.original_occurrence_at, issue.author_id, issue.on_behalf_of_id) == (AHEAD, author, on_behalf_of)


async def _agent_series_moved_to_sam(db: AsyncSession, w: World) -> int:
    """A series ``for_alex`` saved for alex, after ``for_alex`` was moved to sam and one run skipped; its id."""
    pattern = await new_pattern(db, w, "for_alex", "By for_alex")
    await _work_for(db, w, "for_alex", "sam")
    assert await _materialize(db, pattern.id) == 0
    return pattern.id


async def _edited_series_moved_to(db: AsyncSession, client: AsyncClient, w: World, person: str | None) -> int:
    """A series of ``sam`` that ``for_alex`` (for alex) edited, after ``for_alex`` was moved; one run skipped."""
    pattern = await new_pattern(db, w, "sam", "By sam")
    await _patch(client, db, w, "for_alex", pattern.id, template_subject="Rewritten")
    await _work_for(db, w, "for_alex", person)
    assert await _materialize(db, pattern.id) == 0
    return pattern.id


# ---------------------------------------------------------------------------
# What a save records
# ---------------------------------------------------------------------------


async def test_a_save_records_the_person_of_the_author_and_of_the_last_writer(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    alex = w.user("alex").id
    by_agent = await _stored(db_session, (await new_pattern(db_session, w, "for_alex", "By for_alex")).id)
    assert (by_agent.author_person_id, by_agent.last_writer_person_id) == (alex, alex)
    by_loner = await _stored(db_session, (await new_pattern(db_session, w, "loner", "By loner")).id)
    assert (by_loner.author_person_id, by_loner.last_writer_person_id) == (None, None)

    by_sam = await new_pattern(db_session, w, "sam", "By sam")
    await _patch(client, db_session, w, "for_alex", by_sam.id, name="Renamed")
    stored = await _stored(db_session, by_sam.id)
    assert (stored.author_person_id, stored.last_writer_person_id) == (None, alex)

    assert await _materialize(db_session, by_agent.id) == len(DUE) + 1
    issues = await issues_of(db_session, by_agent.id)
    assert {(i.author_id, i.on_behalf_of_id) for i in issues} == {(w.user("for_alex").id, alex)}


# ---------------------------------------------------------------------------
# The author
# ---------------------------------------------------------------------------


async def test_an_agent_moved_to_another_person_creates_nothing_and_audits_once(
    db_session: AsyncSession, world: World
) -> None:
    w = world
    pattern_id = await _agent_series_moved_to_sam(db_session, w)

    assert await issues_of(db_session, pattern_id) == []
    assert _reassigned_skips(await exceptions_of(db_session, pattern_id))
    [row] = await refusals(db_session, w.user("for_alex"))
    assert (row.permission, row.project_id) == (None, w.home.id)
    assert {k: row.details[k] for k in ("reason", "on_behalf_of", "works_for")} == {
        "reason": REASSIGNED,
        "on_behalf_of": w.user("alex").id,
        "works_for": w.user("sam").id,
    }
    # A run that skips nothing new writes nothing.
    assert await _materialize(db_session, pattern_id) == 0
    assert len(await refusals(db_session, w.user("for_alex"))) == 1


async def test_moving_the_agent_back_resumes_the_series_for_the_first_person(
    db_session: AsyncSession, world: World
) -> None:
    w = world
    pattern_id = await _agent_series_moved_to_sam(db_session, w)
    await _work_for(db_session, w, "for_alex", "alex")

    await _assert_resumed(db_session, pattern_id, w.user("for_alex").id, w.user("alex").id)
    assert _reassigned_skips([e for e in await exceptions_of(db_session, pattern_id) if e.kind == "skip"])


async def _taken_over(db: AsyncSession, user_id: int) -> list[SecurityAuditLog]:
    stmt = select(SecurityAuditLog).where(
        SecurityAuditLog.user_id == user_id, SecurityAuditLog.event_type == "recurring_pattern_taken_over"
    )
    return list(await db.scalars(stmt))


async def test_the_agent_editing_again_resumes_the_series_for_its_new_person_as_a_take_over(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    pattern_id = await _agent_series_moved_to_sam(db_session, w)

    await _resave(client, db_session, w, "for_alex", pattern_id, "update")
    stored = await _stored(db_session, pattern_id)
    assert (stored.author_person_id, stored.last_writer_person_id) == (w.user("sam").id,) * 2
    [row] = await _taken_over(db_session, w.user("for_alex").id)
    assert row.details == {"previous_author_id": w.user("for_alex").id, "previous_author_person_id": w.user("alex").id}
    await _assert_resumed(db_session, pattern_id, w.user("for_alex").id, w.user("sam").id)


async def test_an_override_by_the_moved_agent_author_does_not_change_its_person(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    pattern_id = await _agent_series_moved_to_sam(db_session, w)

    await _resave(client, db_session, w, "for_alex", pattern_id, "override")
    stored = await _stored(db_session, pattern_id)
    assert (stored.author_person_id, stored.last_writer_person_id) == (w.user("alex").id, w.user("sam").id)
    assert await _taken_over(db_session, w.user("for_alex").id) == []
    assert await _materialize(db_session, pattern_id, NOW + timedelta(days=1)) == 0
    assert {e.reason for e in await exceptions_of(db_session, pattern_id) if e.kind == "skip"} == {REASSIGNED}


async def test_the_reassignment_is_named_before_the_new_persons_refusal(db_session: AsyncSession, world: World) -> None:
    """Moved to priya, who cannot reach ``home``: the reason is the move, not priya's permissions."""
    w = world
    pattern = await new_pattern(db_session, w, "for_alex", "By for_alex")
    await _work_for(db_session, w, "for_alex", "priya")

    assert await _materialize(db_session, pattern.id) == 0
    assert _reassigned_skips(await exceptions_of(db_session, pattern.id))


async def test_an_agents_split_records_its_current_person_on_the_new_series_only(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    pattern_id = await _agent_series_moved_to_sam(db_session, w)
    body = {
        "occurrence_at": AHEAD.isoformat(),
        "new_pattern": {
            "name": "Split",
            "template_tracker_id": w.tracker.id,
            "template_subject": "Split",
            "freq": "daily",
            "dtstart": DTSTART.isoformat(),
            "timezone": "UTC",
            "creation_lead_time_days": 1,
        },
    }
    resp = await _send(client, w, "for_alex", "POST", f"{pattern_id}/split/", body)
    assert resp.status_code in (200, 201), resp.text
    new = await _stored(db_session, resp.json()["id"])
    old = await _stored(db_session, pattern_id)
    sam, alex = w.user("sam").id, w.user("alex").id
    assert (new.author_person_id, new.last_writer_person_id) == (sam, sam)
    assert (old.author_person_id, old.last_writer_person_id) == (alex, alex)


async def test_a_take_over_by_a_person_resumes_the_series_as_them(db_session: AsyncSession, world: World) -> None:
    w = world
    pattern_id = await _agent_series_moved_to_sam(db_session, w)
    stored = await _stored(db_session, pattern_id)

    await _service.take_over(db_session, stored, w.user("sam"), lock_version=stored.lock_version)
    await db_session.commit()

    await _assert_resumed(db_session, pattern_id, w.user("sam").id, None)


async def test_the_agent_taking_its_own_series_over_records_its_new_person(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    pattern_id = await _agent_series_moved_to_sam(db_session, w)

    resp = await _send(
        client, w, "for_alex", "POST", f"{pattern_id}/take-over/",
        {"lock_version": (await _stored(db_session, pattern_id)).lock_version},
    )  # fmt: skip
    assert resp.status_code == 200, resp.text

    stmt = select(SecurityAuditLog).where(
        SecurityAuditLog.user_id == w.user("for_alex").id,
        SecurityAuditLog.event_type == "recurring_pattern_taken_over",
    )
    [row] = list(await db_session.scalars(stmt))
    assert row.details == {"previous_author_id": w.user("for_alex").id, "previous_author_person_id": w.user("alex").id}
    await _assert_resumed(db_session, pattern_id, w.user("for_alex").id, w.user("sam").id)


async def test_taking_over_ones_own_series_for_the_same_person_still_changes_nothing(
    db_session: AsyncSession, world: World
) -> None:
    w = world
    pattern = await new_pattern(db_session, w, "for_alex", "By for_alex")
    stored = await _stored(db_session, pattern.id)
    version = stored.lock_version
    await _service.take_over(db_session, stored, w.user("for_alex"), lock_version=version)
    await db_session.commit()
    assert (await _stored(db_session, pattern.id)).lock_version == version


@pytest.mark.parametrize(("author", "before", "after"), [("for_alex", "alex", None), ("loner", None, "alex")])
async def test_an_agent_made_autonomous_or_given_a_person_is_skipped_too(
    db_session: AsyncSession, world: World, author: str, before: str | None, after: str | None
) -> None:
    w = world
    pattern = await new_pattern(db_session, w, author, f"By {author}")
    await _work_for(db_session, w, author, after)

    assert await _materialize(db_session, pattern.id) == 0
    assert _reassigned_skips(await exceptions_of(db_session, pattern.id))
    [row] = await refusals(db_session, w.user(author))
    expected = {"on_behalf_of": w.user(before).id if before else None, "works_for": w.user(after).id if after else None}
    assert {k: row.details[k] for k in expected} == expected


async def test_an_inactive_author_is_named_before_the_reassignment(db_session: AsyncSession, world: World) -> None:
    w = world
    pattern = await new_pattern(db_session, w, "for_alex", "By for_alex")
    w.user("for_alex").status = "locked"
    await _work_for(db_session, w, "for_alex", "sam")

    assert await _materialize(db_session, pattern.id) == 0
    assert {e.reason for e in await exceptions_of(db_session, pattern.id)} == {"author_inactive"}


async def test_a_persons_series_is_not_affected(db_session: AsyncSession, world: World) -> None:
    w = world
    pattern = await new_pattern(db_session, w, "alex", "By alex")
    await _work_for(db_session, w, "for_alex", "sam")
    assert await _materialize(db_session, pattern.id) == len(DUE) + 1
    assert await exceptions_of(db_session, pattern.id) == []


# ---------------------------------------------------------------------------
# The last writer
# ---------------------------------------------------------------------------


async def test_a_last_writer_moved_to_another_person_stops_the_series(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    pattern_id = await _edited_series_moved_to(db_session, client, w, "dana")

    assert await issues_of(db_session, pattern_id) == []
    # The skip names the last writer; the audit row keeps the agent's code and says where it came from.
    assert _reassigned_skips(await exceptions_of(db_session, pattern_id), LAST_WRITER_REASSIGNED)
    [row] = await refusals(db_session, w.user("for_alex"))
    assert row.permission is None
    assert (row.resource_type, row.resource_id) == ("recurring_pattern", pattern_id)
    assert {k: row.details[k] for k in ("reason", "on_behalf_of", "works_for", "author_id", "via")} == {
        "reason": REASSIGNED,
        "on_behalf_of": w.user("alex").id,
        "works_for": w.user("dana").id,
        "author_id": w.user("sam").id,
        "via": "last_writer",
    }
    assert await refusals(db_session, w.user("sam")) == []


async def test_moving_the_last_writer_back_resumes_the_series(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    pattern_id = await _edited_series_moved_to(db_session, client, w, "dana")
    await _work_for(db_session, w, "for_alex", "alex")

    await _assert_resumed(db_session, pattern_id, w.user("sam").id, None)


@pytest.mark.parametrize("how", ["update", "override"])
async def test_the_last_writer_saving_again_resumes_the_series(
    client: AsyncClient, db_session: AsyncSession, world: World, how: str
) -> None:
    """``for_alex`` now works for sam, who may manage recurring tasks: its save is checked for sam."""
    w = world
    pattern_id = await _edited_series_moved_to(db_session, client, w, "sam")

    await _resave(client, db_session, w, "for_alex", pattern_id, how)
    stored = await _stored(db_session, pattern_id)
    assert (stored.last_written_by_id, stored.last_writer_person_id) == (w.user("for_alex").id, w.user("sam").id)
    assert stored.author_person_id is None
    await _assert_resumed(db_session, pattern_id, w.user("sam").id, None)


@pytest.mark.parametrize(("who", "how"), [("sam", "update"), ("sam", "take_over"), ("alex", "take_over")])
async def test_the_author_saving_again_or_a_take_over_resumes_the_series(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str, how: str
) -> None:
    """Sam (the author) saves again or takes it over, or alex takes it over: the agent is no longer the last writer."""
    w = world
    pattern_id = await _edited_series_moved_to(db_session, client, w, "dana")

    if how == "update":
        await _patch(client, db_session, w, "sam", pattern_id, name="Checked by sam")
    else:
        stored = await _stored(db_session, pattern_id)
        await _service.take_over(db_session, stored, w.user(who), lock_version=stored.lock_version)
        await db_session.commit()

    await _assert_resumed(db_session, pattern_id, w.user(who).id, None)


# ---------------------------------------------------------------------------
# The reason, as callers see it
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("who", "reason"), [("alex", REASSIGNED), ("dana", "generator")])
async def test_the_rest_occurrence_list_shows_the_reason_to_managers_only(
    client: AsyncClient, db_session: AsyncSession, world: World, who: str, reason: str
) -> None:
    w = world
    pattern_id = await _agent_series_moved_to_sam(db_session, w)

    resp = await _send(client, w, who, "GET", f"{pattern_id}/occurrences/")

    assert resp.status_code == 200, resp.text
    assert [(s["reason"], s["missing_permission"]) for s in resp.json()["skipped"]] == [(reason, None)] * 3


async def test_the_web_pattern_page_shows_the_reason(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    pattern_id = await _agent_series_moved_to_sam(db_session, w)
    text = "The agent now works for another person than the one it saved the pattern for"

    client.cookies.set("access_token", _make_access_token(w.user("alex"), get_settings()))
    page = await client.get(f"/projects/{w.home.key}/recurring-patterns/{pattern_id}/")
    assert page.status_code == 200, page.text
    assert page.text.count(text) == 3

    client.cookies.set("access_token", _make_access_token(w.user("dana"), get_settings()))
    page = await client.get(f"/projects/{w.home.key}/recurring-patterns/{pattern_id}/")
    assert page.status_code == 200, page.text
    assert text not in page.text and page.text.count("Skipped by the generator") == 3


async def test_an_agent_re_authoring_for_its_new_person_meets_that_persons_workflow(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """Saving its series for a new person is a take-over: the template status is judged for that person too."""
    from specivo.models.workflow import WorkflowTransition
    from tests.factories.lookups import StatusFactory

    w = world
    db = db_session
    doing = StatusFactory.build(name="Snapshot Doing", position=50, category="active")
    db.add(doing)
    await db.flush()
    # A Planner (alex, and the agent itself) may create in Doing; sam's Scheduler role may not.
    db.add(
        WorkflowTransition(
            tracker_id=w.tracker.id, role_id=w.roles["Planner"].id, old_status_id=w.status.id, new_status_id=doing.id
        )
    )
    await db.commit()
    pattern = await new_pattern(db, w, "for_alex", "Doing series", template_status_id=doing.id)
    pattern_id, alex_id = pattern.id, w.user("alex").id
    await _work_for(db, w, "for_alex", "sam")

    body = {"name": "Saved again", "lock_version": (await _stored(db, pattern_id)).lock_version}
    resp = await _send(client, w, "for_alex", "PATCH", f"{pattern_id}/", body)
    assert resp.status_code == 403, resp.text
    assert resp.json()["errors"][0]["code"] == REFUSED
    stored = await _stored(db, pattern_id)
    assert (stored.name, stored.author_person_id) == ("Doing series", alex_id)
