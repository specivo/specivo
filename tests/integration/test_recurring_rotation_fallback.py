"""A rotation member who can no longer be assigned is passed over at generation (world: ``issue_assignee_world``).

A roster is vetted when the pattern is saved; these tests store the roster
directly, as if its members had changed since. Each occurrence goes to the
next roster entry that may be assigned issues of the project now. A skipped
member loses that turn and comes back in their own place in the cycle; when
nobody on the roster may be assigned, the occurrence is created unassigned,
the cursor stays put and a ``recurring_rotation_unassigned`` warning is logged.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.member import Member
from specivo.models.recurring_pattern import RecurringPattern
from specivo.schemas.recurring_pattern import OccurrenceOverride
from specivo.services.permission_service import clear_role_cache
from specivo.services.recurring_pattern_service import RecurringPatternService
from tests.factories.recurring_pattern import RecurringPatternFactory
from tests.integration.issue_assignee_world import World, build_world, stored

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_GENERATION_LOGGER = "specivo.services.recurring_generation"


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "RRF")


async def _rotating_pattern(db: AsyncSession, w: World, roster: list[str], **fields: object) -> RecurringPattern:
    values: dict[str, object] = {
        "project_id": w.main.id,
        "author_id": w.user("creator").id,
        "template_tracker_id": w.tracker.id,
        "template_status_id": w.status.id,
        "freq": "daily",
        "dtstart": datetime(2026, 1, 1, 9, 0, tzinfo=UTC),
        "creation_lead_time_days": 1,
        "assignee_rotation": {"user_ids": [w.user(name).id for name in roster]},
    }
    pattern = RecurringPatternFactory.build(**(values | fields))
    db.add(pattern)
    await db.commit()
    return pattern


async def _generate(db: AsyncSession, pattern: RecurringPattern, day: int) -> list[int | None]:
    """Generate the occurrences of January 1 to *day*; the assignees of the new issues, in occurrence order."""
    created = await RecurringPatternService().materialize(db, pattern, datetime(2026, 1, day, 8, 0, tzinfo=UTC))
    await db.commit()
    created.sort(key=lambda issue: issue.original_occurrence_at or datetime.min.replace(tzinfo=UTC))
    return [(await stored(db, issue.id)).assigned_to_id for issue in created]


async def _remove_from_main(db: AsyncSession, w: World, name: str) -> None:
    await db.execute(delete(Member).where(Member.user_id == w.user(name).id, Member.project_id == w.main.id))
    await db.commit()
    clear_role_cache(db)


@pytest.mark.parametrize("gone", ["idle", "stranger"])
async def test_an_unassignable_member_is_passed_over_for_the_next_one(
    db_session: AsyncSession, world: World, gone: str
) -> None:
    w = world
    pattern = await _rotating_pattern(db_session, w, ["mate", gone, "bot"])

    assignees = await _generate(db_session, pattern, 2)

    assert assignees == [w.user("mate").id, w.user("bot").id]
    # Past the member who got the second occurrence: the skipped one's turn is used up.
    assert pattern.rotation_index == 3


async def test_a_member_removed_from_the_project_is_passed_over(db_session: AsyncSession, world: World) -> None:
    w = world
    pattern = await _rotating_pattern(db_session, w, ["mate", "bot"])
    await _remove_from_main(db_session, w, "mate")

    assignees = await _generate(db_session, pattern, 2)

    assert assignees == [w.user("bot").id, w.user("bot").id]


async def test_with_nobody_assignable_the_occurrence_is_unassigned_and_logged(
    db_session: AsyncSession, world: World, caplog: pytest.LogCaptureFixture
) -> None:
    w = world
    # A default assignee does not stand in for a rotation nobody can take.
    pattern = await _rotating_pattern(
        db_session, w, ["idle", "stranger", "colleague"], template_assigned_to_id=w.user("mate").id
    )

    with caplog.at_level(logging.WARNING, logger=_GENERATION_LOGGER):
        assignees = await _generate(db_session, pattern, 1)

    assert assignees == [None]
    assert pattern.rotation_index == 0
    (record,) = [r for r in caplog.records if getattr(r, "event", None) == "recurring_rotation_unassigned"]
    assert record.levelno == logging.WARNING
    assert record.__dict__["pattern_id"] == pattern.id
    assert record.__dict__["project_id"] == w.main.id
    assert record.__dict__["occurrence_at"] == datetime(2026, 1, 1, 9, 0, tzinfo=UTC).isoformat()
    assert record.__dict__["passed_over_user_ids"] == [w.user(n).id for n in ("idle", "stranger", "colleague")]


async def test_a_skipped_member_loses_the_turn_and_rejoins_in_their_place(
    db_session: AsyncSession, world: World
) -> None:
    w = world
    mate, idle, bot = (w.user(n).id for n in ("mate", "idle", "bot"))
    pattern = await _rotating_pattern(db_session, w, ["mate", "idle", "bot"])

    # Jan 1 -> mate, Jan 2 -> idle cannot be assigned, so bot.
    assert await _generate(db_session, pattern, 2) == [mate, bot]

    w.user("idle").status = "active"
    await db_session.commit()
    clear_role_cache(db_session)

    # The cycle goes on from after bot: mate, then idle in idle's own place, then bot. Idle is owed nothing.
    assert await _generate(db_session, pattern, 5) == [mate, idle, bot]
    assert pattern.rotation_index == 6


async def test_an_override_assignee_still_uses_up_a_rotation_turn(db_session: AsyncSession, world: World) -> None:
    w = world
    mate, bot = w.user("mate").id, w.user("bot").id
    pattern = await _rotating_pattern(db_session, w, ["mate", "bot"])
    await RecurringPatternService().override_occurrence(
        db_session,
        pattern,
        datetime(2026, 1, 1, 9, 0, tzinfo=UTC),
        OccurrenceOverride(assigned_to_id=bot),
        w.user("creator"),
    )
    await db_session.commit()

    assert await _generate(db_session, pattern, 2) == [bot, bot]
    assert pattern.rotation_index == 2


async def test_an_override_assignee_with_nobody_assignable_in_the_rotation_logs_no_fallback(
    db_session: AsyncSession, world: World, caplog: pytest.LogCaptureFixture
) -> None:
    w = world
    mate = w.user("mate").id
    pattern = await _rotating_pattern(db_session, w, ["idle", "stranger"])
    await RecurringPatternService().override_occurrence(
        db_session,
        pattern,
        datetime(2026, 1, 1, 9, 0, tzinfo=UTC),
        OccurrenceOverride(assigned_to_id=mate),
        w.user("creator"),
    )
    await db_session.commit()

    with caplog.at_level(logging.INFO, logger=_GENERATION_LOGGER):
        assert await _generate(db_session, pattern, 1) == [mate]

    assert not [r for r in caplog.records if str(getattr(r, "event", "")).startswith("recurring_rotation_")]
    assert pattern.rotation_index == 0


async def test_an_agents_pattern_passes_over_members_by_the_same_rule(db_session: AsyncSession, world: World) -> None:
    """``helper`` works for ``creator``: the roster is checked under the acting principal, the person included.

    A person who may add issues in ``main`` can list all of its members, so
    no roster member can be unassignable for the person alone; this pins the
    agent path of generation to the same rule.
    """
    w = world
    helper = w.user("helper")
    # Saved by ``helper`` for its person, as the pattern service records it.
    pattern = await _rotating_pattern(
        db_session, w, ["idle", "mate"], author_id=helper.id, author_person_id=helper.works_for_id
    )

    assert await _generate(db_session, pattern, 2) == [w.user("mate").id, w.user("mate").id]


async def test_flexible_mode_passes_over_an_unassignable_member(db_session: AsyncSession, world: World) -> None:
    w = world
    pattern = await _rotating_pattern(db_session, w, ["idle", "bot"], anchor_mode="flexible")

    assert await _generate(db_session, pattern, 3) == [w.user("bot").id]
    assert pattern.rotation_index == 2
