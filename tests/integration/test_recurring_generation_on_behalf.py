"""Recurring generation of a pattern saved by an agent acting for a person (world: ``on_behalf_recurring_world``).

Generation writes as the pattern's author. For an agent working for a person
it checks that person: while they may not add issues in the project (lost
access, or not active), no issue is created and each due occurrence is
recorded as skipped with the refusal code as its reason, audited once; later
occurrences in the window wait. The pattern is left as it is, so the series
resumes when access returns. The author's own check is in
``test_recurring_author_check``.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.journal import Journal
from specivo.schemas.recurring_pattern import OccurrenceOverride
from specivo.services.permission_service import clear_role_cache
from specivo.services.recurring_pattern_service import RecurringPatternService
from specivo.tasks import recurring
from tests.integration.on_behalf_recurring_world import (
    DTSTART,
    INACTIVE,
    REFUSED,
    World,
    build_world,
    exceptions_of,
    issues_of,
    join,
    leave,
    new_pattern,
    refusals,
    stored_pattern,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

#: Two days and an hour after the first occurrence: three are due, the fourth is inside the one-day lead time.
NOW = DTSTART + timedelta(days=2, hours=1)
DUE = [DTSTART + timedelta(days=d) for d in range(3)]
AHEAD = DTSTART + timedelta(days=3)

_service = RecurringPatternService()


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "ORG")


async def _materialize(db: AsyncSession, pattern_id: int) -> int:
    pattern = await stored_pattern(db, pattern_id)
    assert pattern is not None
    created = await _service.materialize(db, pattern, NOW)
    await db.commit()
    return len(created)


async def test_an_agent_whose_person_lost_access_creates_nothing_and_records_the_skips(
    db_session: AsyncSession, world: World
) -> None:
    w = world
    pattern = await new_pattern(db_session, w, "for_alex", "Agent check")
    await leave(db_session, w.user("alex"), w.home)

    assert await _materialize(db_session, pattern.id) == 0

    assert await issues_of(db_session, pattern.id) == []
    skips = await exceptions_of(db_session, pattern.id)
    assert [(e.occurrence_at, e.kind, e.reason, e.missing_permission) for e in skips] == [
        (d, "skip", REFUSED, "add_issues") for d in DUE
    ]
    stored = await stored_pattern(db_session, pattern.id)
    assert stored is not None and stored.enabled and stored.last_run_at == NOW
    rows = await refusals(db_session, w.user("for_alex"))
    assert len(rows) == 1
    assert rows[0].details["reason"] == REFUSED and rows[0].details["on_behalf_of"] == w.user("alex").id
    assert rows[0].permission == "add_issues" and rows[0].project_id == w.home.id

    # A second run finds nothing new to skip: no issue, no new skip, no new audit row.
    assert await _materialize(db_session, pattern.id) == 0
    assert len(await exceptions_of(db_session, pattern.id)) == len(DUE)
    assert len(await refusals(db_session, w.user("for_alex"))) == 1


async def test_an_agent_whose_person_is_not_active_creates_nothing(db_session: AsyncSession, world: World) -> None:
    w = world
    pattern = await new_pattern(db_session, w, "for_alex", "Agent check")
    w.user("alex").status = "locked"
    await db_session.commit()

    assert await _materialize(db_session, pattern.id) == 0

    assert await issues_of(db_session, pattern.id) == []
    assert {(e.reason, e.missing_permission) for e in await exceptions_of(db_session, pattern.id)} == {(INACTIVE, None)}


async def test_generation_resumes_when_access_returns(db_session: AsyncSession, world: World) -> None:
    w = world
    pattern = await new_pattern(db_session, w, "for_alex", "Agent check")
    await leave(db_session, w.user("alex"), w.home)
    assert await _materialize(db_session, pattern.id) == 0

    await join(db_session, w.user("alex"), w.home, w.roles["Planner"])
    await db_session.commit()
    clear_role_cache(db_session)

    # The skipped occurrences stay skipped; the next one is generated, by the agent for its person.
    assert await _materialize(db_session, pattern.id) == 1
    [issue] = await issues_of(db_session, pattern.id)
    assert issue.original_occurrence_at == AHEAD and issue.author_id == w.user("for_alex").id
    journal = await db_session.scalar(select(Journal).where(Journal.issue_id == issue.id))
    assert journal is not None and journal.on_behalf_of_id == w.user("alex").id


@pytest.mark.parametrize("author", ["for_alex", "loner"])
async def test_an_agent_for_a_member_and_an_autonomous_agent_generate_as_before(
    db_session: AsyncSession, world: World, author: str
) -> None:
    w = world
    pattern = await new_pattern(db_session, w, author, f"By {author}")

    assert await _materialize(db_session, pattern.id) == len(DUE) + 1

    issues = await issues_of(db_session, pattern.id)
    assert [i.original_occurrence_at for i in issues] == [*DUE, AHEAD]
    assert await exceptions_of(db_session, pattern.id) == []
    assert await refusals(db_session, w.user(author)) == []
    # The history names the person an agent works for, and nobody for an autonomous one.
    journal = await db_session.scalar(select(Journal).where(Journal.issue_id == issues[0].id))
    assert journal is not None and journal.user_id == w.user(author).id
    assert journal.on_behalf_of_id == (w.user("alex").id if author == "for_alex" else None)
    # So does every generated issue: it counts as the person's own under the "own" issue visibility.
    assert {i.on_behalf_of_id for i in issues} == {w.user("alex").id if author == "for_alex" else None}


async def test_a_persons_pattern_is_not_checked_for_another_person(db_session: AsyncSession, world: World) -> None:
    """A person's own pattern has no person to check: it is generated with no ``on_behalf_of``.

    The author's own check (a person who left the project) is in ``test_recurring_author_check``.
    """
    w = world
    pattern = await new_pattern(db_session, w, "alex", "Person check")

    assert await _materialize(db_session, pattern.id) == len(DUE) + 1
    assert await exceptions_of(db_session, pattern.id) == []
    assert {i.on_behalf_of_id for i in await issues_of(db_session, pattern.id)} == {None}
    assert await refusals(db_session, w.user("alex")) == []


async def test_flexible_pattern_skips_its_due_occurrences_at_once_and_resumes(
    db_session: AsyncSession, world: World
) -> None:
    w = world
    pattern = await new_pattern(db_session, w, "for_alex", "Flexible", anchor_mode="flexible")
    await leave(db_session, w.user("alex"), w.home)

    assert await _materialize(db_session, pattern.id) == 0
    assert [(e.occurrence_at, e.reason) for e in await exceptions_of(db_session, pattern.id)] == [
        (d, REFUSED) for d in DUE
    ]

    await join(db_session, w.user("alex"), w.home, w.roles["Planner"])
    await db_session.commit()
    clear_role_cache(db_session)
    assert await _materialize(db_session, pattern.id) == 1
    assert [i.original_occurrence_at for i in await issues_of(db_session, pattern.id)] == [AHEAD]


async def test_a_refused_override_becomes_a_skip_and_a_new_override_clears_the_reason(
    db_session: AsyncSession, world: World
) -> None:
    w = world
    pattern = await new_pattern(db_session, w, "for_alex", "Agent check")
    service = RecurringPatternService()
    await service.override_occurrence(
        db_session, pattern, DUE[0], OccurrenceOverride(subject="Special"), w.user("alex")
    )
    await db_session.commit()
    await leave(db_session, w.user("alex"), w.home)

    assert await _materialize(db_session, pattern.id) == 0
    first = (await exceptions_of(db_session, pattern.id))[0]
    assert (first.occurrence_at, first.kind, first.reason, first.override_payload) == (DUE[0], "skip", REFUSED, None)

    stored = await stored_pattern(db_session, pattern.id)
    assert stored is not None
    await service.override_occurrence(db_session, stored, DUE[0], OccurrenceOverride(subject="Again"), w.user("alex"))
    await db_session.commit()
    first = (await exceptions_of(db_session, pattern.id))[0]
    assert (first.kind, first.reason, first.missing_permission, first.override_payload) == (
        "override",
        None,
        None,
        {"subject": "Again"},
    )


async def test_the_celery_poller_isolates_a_refused_pattern(db_session: AsyncSession, world: World) -> None:
    w = world
    refused = await new_pattern(db_session, w, "for_priya", "Refused")
    allowed = await new_pattern(db_session, w, "loner", "Allowed")

    processed, created, errors = await recurring._generate_for_session(db_session, NOW, batch_size=10)

    # Three patterns: the world's own (by alex), the refused one and the allowed one.
    assert (processed, errors) == (3, 0)
    assert await issues_of(db_session, refused.id) == []
    assert {e.reason for e in await exceptions_of(db_session, refused.id)} == {REFUSED}
    assert len(await issues_of(db_session, allowed.id)) == len(DUE) + 1
    assert created == 2 * (len(DUE) + 1)
