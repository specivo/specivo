"""Measured agent time (``specivo/services/agent_time_service.py``): sum, wall clock, roll-up and visibility.

The world of the spend report tests with its own prefix (projects ``ATA`` and
``ATB``; ``ATA-1`` public, ``ATA-2`` private). The manager sees every entry,
alice and bob only their own, carol every entry but those of private issues,
dave is not a member. Spans are half-open ``[start, end)`` on 2026-03-05 (UTC).
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.models.issue import Issue
from specivo.models.time_entry import TimeEntryActivity
from specivo.models.user import User
from specivo.services.agent_time_service import AgentTime, AgentTimeService
from specivo.services.ai_usage_service import issue_subtree_ids
from tests.factories.issue import IssueFactory
from tests.factories.time_entry import TimeEntryFactory
from tests.services.test_ai_spend_reports import World, build_world, entry

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

_svc = AgentTimeService()
DAY = date(2026, 3, 5)


def at(hour: float) -> datetime:
    """2026-03-05 at *hour* (fractions are minutes), UTC."""
    return datetime(2026, 3, 5, tzinfo=UTC) + timedelta(hours=hour)


async def measured(
    db: AsyncSession,
    w: World,
    user: User,
    issue: Issue | None,
    spans: list[tuple[float, float]],
    *,
    active: int | None = None,
    session: str = "s1",
    version: int = 1,
    excluded: bool = False,
) -> AiUsageEntry:
    """An entry with measured time: *spans* in hours of the day; *active* defaults to their total length."""
    row = await entry(db, user, project=w.p, day=DAY, api="1", issue=issue, excluded=excluded)
    row.active_spans = [Range(at(a), at(b), bounds="[)") for a, b in spans]
    row.active_seconds = active if active is not None else int(sum((b - a) * 3600 for a, b in spans))
    row.active_time_version = version
    row.external_session_id = session
    await db.flush()
    return row


async def child(db: AsyncSession, parent: Issue, number: int, *, private: bool = False) -> Issue:
    issue = IssueFactory.build(
        project_id=parent.project_id,
        project_key=parent.project_key,
        tracker_id=parent.tracker_id,
        status_id=parent.status_id,
        priority_id=parent.priority_id,
        author_id=parent.author_id,
        sequence_number=number,
        subject=f"Child {number}",
        parent_id=parent.id,
        is_private=private,
    )
    db.add(issue)
    await db.flush()
    return issue


async def of(db: AsyncSession, w: World, user: User, issue: Issue, sub: bool = True, **kw: bool) -> AgentTime:
    return await _svc.for_issue(db, user, w.p, issue, include_subissues=sub, **kw)


@pytest_asyncio.fixture
async def w(db_session: AsyncSession) -> World:
    return await build_world(db_session, "at")


# ---------------------------------------------------------------------------
# Sum and union
# ---------------------------------------------------------------------------


async def test_overlapping_spans_of_two_sessions_give_union_and_sum(db_session: AsyncSession, w: World) -> None:
    db = db_session
    await measured(db, w, w.alice, w.public_issue, [(9, 10)], session="a")
    await measured(db, w, w.bob, w.public_issue, [(9.5, 10.5)], session="b")
    agent = await of(db, w, w.mgr, w.public_issue)
    assert agent.wall_seconds == 5400  # 09:00-10:30, the overlap once
    assert agent.active_seconds == 7200
    assert (agent.measured_entries, agent.unmeasured_entries, agent.sessions) == (2, 0, 2)
    assert agent.versions == (1,)
    assert agent.wall_seconds <= agent.active_seconds
    assert not agent.partial_view


async def test_parallel_threads_in_one_record_and_touching_spans(db_session: AsyncSession, w: World) -> None:
    db = db_session
    # Two threads in one record: 1.5 h of agent time inside one hour of wall clock.
    await measured(db, w, w.alice, w.public_issue, [(9, 10)], active=5400, session="a")
    # Touching spans of another session of the same tool merge into one range.
    await measured(db, w, w.alice, w.public_issue, [(10, 10.5)], session="a")
    await measured(db, w, w.alice, w.public_issue, [(10.5, 11), (12, 12.25)], session="c")
    agent = await of(db, w, w.mgr, w.public_issue)
    assert agent.wall_seconds == 2 * 3600 + 900
    assert agent.active_seconds == 5400 + 1800 + 1800 + 900
    assert agent.sessions == 2


async def test_unmeasured_and_excluded_entries(db_session: AsyncSession, w: World) -> None:
    db = db_session
    await entry(db, w.alice, project=w.p, day=DAY, api="1", issue=w.public_issue)
    agent = await of(db, w, w.mgr, w.public_issue)
    assert (agent.measured, agent.unmeasured_entries, agent.wall_seconds, agent.active_seconds) == (False, 1, 0, 0)

    await measured(db, w, w.alice, w.public_issue, [(9, 10)])
    await measured(db, w, w.bob, w.public_issue, [(13, 15)], excluded=True)
    await entry(db, w.bob, project=w.p, day=DAY, api="1", issue=w.public_issue, excluded=True)
    agent = await of(db, w, w.mgr, w.public_issue)
    assert (agent.wall_seconds, agent.active_seconds) == (3600, 3600)
    assert (agent.measured_entries, agent.unmeasured_entries) == (1, 1)
    assert agent.partly_measured


async def test_versions_are_listed(db_session: AsyncSession, w: World) -> None:
    db = db_session
    await measured(db, w, w.alice, w.public_issue, [(9, 10)], version=2)
    await measured(db, w, w.alice, w.public_issue, [(11, 12)], version=1)
    await measured(db, w, w.alice, w.public_issue, [(13, 14)], version=2)
    assert (await of(db, w, w.mgr, w.public_issue)).versions == (1, 2)


async def test_other_issues_and_projects_are_not_counted(db_session: AsyncSession, w: World) -> None:
    db = db_session
    await measured(db, w, w.alice, w.public_issue, [(9, 10)])
    await measured(db, w, w.alice, w.private_issue, [(9, 12)])
    await measured(db, w, w.alice, None, [(9, 12)])
    agent = await of(db, w, w.mgr, w.public_issue)
    assert (agent.wall_seconds, agent.measured_entries) == (3600, 1)


# ---------------------------------------------------------------------------
# Roll-up to the parent
# ---------------------------------------------------------------------------


async def test_parent_rolls_up_the_subtree_with_one_union(db_session: AsyncSession, w: World) -> None:
    db = db_session
    sub = await child(db, w.public_issue, 3)
    grand = await child(db, sub, 4)
    await measured(db, w, w.alice, w.public_issue, [(9, 10)], session="p")
    # Two sub-issues worked on at the same time: the overlap counts once.
    await measured(db, w, w.bob, sub, [(9.5, 11)], session="s")
    await measured(db, w, w.alice, grand, [(10.5, 12)], session="g")
    agent = await of(db, w, w.mgr, w.public_issue)
    assert agent.wall_seconds == 3 * 3600  # 09:00-12:00
    assert agent.active_seconds == 3600 + 5400 + 5400
    assert (agent.measured_entries, agent.sessions) == (3, 3)

    only = await of(db, w, w.mgr, w.public_issue, sub=False)
    assert (only.wall_seconds, only.active_seconds, only.measured_entries) == (3600, 3600, 1)
    middle = await of(db, w, w.mgr, sub)
    assert (middle.wall_seconds, middle.measured_entries) == (int(2.5 * 3600), 2)


async def test_hidden_sub_issue_is_left_out_of_the_roll_up(db_session: AsyncSession, w: World) -> None:
    db = db_session
    hidden = await child(db, w.public_issue, 3, private=True)
    await measured(db, w, w.alice, w.public_issue, [(9, 10)], session="p")
    await measured(db, w, w.bob, hidden, [(12, 14)], session="h")
    # Carol's own entry on the hidden sub-issue does not count for her either.
    await measured(db, w, w.carol, hidden, [(15, 16)], session="c")
    await db.commit()

    mgr = await of(db, w, w.mgr, w.public_issue)
    assert (mgr.wall_seconds, mgr.measured_entries, mgr.partial_view) == (4 * 3600, 3, False)
    carol = await of(db, w, w.carol, w.public_issue)
    assert (carol.wall_seconds, carol.active_seconds, carol.measured_entries) == (3600, 3600, 1)
    # Nothing tells her the hidden sub-issue has usage: the flag looks at issues she can see only.
    assert not carol.partial_view


async def test_own_visibility_counts_own_entries_only(db_session: AsyncSession, w: World) -> None:
    db = db_session
    await measured(db, w, w.alice, w.public_issue, [(9, 10)], session="a")
    await measured(db, w, w.bob, w.public_issue, [(9.5, 11)], session="b")
    alice = await of(db, w, w.alice, w.public_issue)
    assert (alice.wall_seconds, alice.measured_entries, alice.partial_view) == (3600, 1, True)
    bob = await of(db, w, w.bob, w.public_issue)
    assert (bob.wall_seconds, bob.measured_entries) == (5400, 1)
    # Not a member, no own entries: nothing.
    dave = await of(db, w, w.dave, w.public_issue)
    assert (dave.measured_entries, dave.unmeasured_entries, dave.wall_seconds) == (0, 0, 0)
    # Without view_ai_usage nothing says that others' entries exist.
    assert not dave.partial_view
    admin = await of(db, w, w.admin, w.public_issue)
    assert (admin.wall_seconds, admin.partial_view) == (int(2 * 3600), False)


# ---------------------------------------------------------------------------
# The grouped form
# ---------------------------------------------------------------------------


async def test_grouped_rows_and_total_are_each_a_union(db_session: AsyncSession, w: World) -> None:
    db = db_session
    await measured(db, w, w.alice, w.public_issue, [(9, 10)], session="a1")
    await measured(db, w, w.alice, w.public_issue, [(9.5, 10.5)], session="a2")
    await measured(db, w, w.bob, w.public_issue, [(10, 12)], session="b")
    await entry(db, w.bob, project=w.p, day=DAY, api="1", issue=w.public_issue)
    await measured(db, w, w.bob, w.public_issue, [(20, 23)], excluded=True)
    result = await _svc.grouped(db, [AiUsageEntry.project_id == w.p.id], [AiUsageEntry.user_id])
    alice, bob = result.groups[(w.alice.id,)], result.groups[(w.bob.id,)]
    assert (alice.wall_seconds, alice.active_seconds, alice.sessions) == (5400, 7200, 2)
    assert (bob.wall_seconds, bob.active_seconds, bob.unmeasured_entries) == (7200, 7200, 1)
    # The total is its own union (09:00-12:00), smaller than the groups' wall clocks added.
    assert result.total.wall_seconds == 3 * 3600
    assert result.total.wall_seconds < alice.wall_seconds + bob.wall_seconds
    assert result.total.active_seconds == alice.active_seconds + bob.active_seconds
    assert (result.total.measured_entries, result.total.unmeasured_entries) == (3, 1)

    by_two = await _svc.grouped(
        db, [AiUsageEntry.project_id == w.p.id], [AiUsageEntry.user_id, AiUsageEntry.external_session_id]
    )
    assert by_two.groups[(w.alice.id, "a2")].wall_seconds == 3600
    assert by_two.groups[(w.bob.id, None)].unmeasured_entries == 1


async def test_grouped_without_entries(db_session: AsyncSession, w: World) -> None:
    result = await _svc.grouped(db_session, [AiUsageEntry.project_id == w.q.id], [AiUsageEntry.user_id])
    assert result.groups == {}
    assert result.total.wall_seconds == 0 and not result.total.measured


# ---------------------------------------------------------------------------
# Hand-logged agent time entries (estimates)
# ---------------------------------------------------------------------------


async def _logged(db: AsyncSession, w: World, user: User, issue: Issue, hours: str, source: str = "mcp") -> None:
    activity = TimeEntryActivity(name=f"at work {issue.id} {hours} {source}", position=900, active=True)
    db.add(activity)
    await db.flush()
    db.add(
        TimeEntryFactory.build(
            project_id=w.p.id,
            issue_id=issue.id,
            user_id=user.id,
            activity_id=activity.id,
            hours=Decimal(hours),
            spent_on=DAY,
            source=source,
        )
    )
    await db.flush()


async def test_estimate_counts_only_on_issues_without_measured_time(db_session: AsyncSession, w: World) -> None:
    db = db_session
    sub = await child(db, w.public_issue, 3)
    await _logged(db, w, w.mgr, w.public_issue, "2.00")
    await _logged(db, w, w.mgr, sub, "1.50")
    await _logged(db, w, w.mgr, sub, "4.00", source="manual")  # a person's hours: not an estimate

    agent = await of(db, w, w.mgr, w.public_issue)
    assert (agent.estimate_hours, agent.estimate_counted_hours, agent.estimate_counted) == (
        Decimal("3.50"),
        Decimal("3.50"),
        True,
    )
    await measured(db, w, w.alice, w.public_issue, [(9, 10)])
    agent = await of(db, w, w.mgr, w.public_issue)
    # Measured wins per issue: the parent's estimate no longer counts, the sub-issue's still does.
    assert (agent.estimate_hours, agent.estimate_counted_hours) == (Decimal("3.50"), Decimal("1.50"))
    assert (agent.wall_seconds, agent.active_seconds) == (3600, 3600)  # never added to measured time
    only = await of(db, w, w.mgr, w.public_issue, sub=False)
    assert (only.estimate_hours, only.estimate_counted) == (Decimal("2.00"), False)
    without = await of(db, w, w.mgr, w.public_issue, estimate=False)
    assert without.estimate_hours == 0


async def test_estimate_follows_time_entry_visibility(db_session: AsyncSession, w: World) -> None:
    db = db_session
    await _logged(db, w, w.mgr, w.public_issue, "2.00")
    await db.commit()
    # Carol may read AI usage but not time entries.
    carol = await of(db, w, w.carol, w.public_issue)
    assert carol.estimate_hours == 0


async def test_subtree_ids_stop_at_the_depth_limit(db_session: AsyncSession, w: World) -> None:
    db = db_session
    parent = w.public_issue
    chain = []
    for number in range(3, 15):
        parent = await child(db, parent, number)
        chain.append(parent.id)
    ids = set((await db.execute(issue_subtree_ids(w.public_issue.id))).scalars())
    assert w.public_issue.id in ids
    assert chain[0] in ids and chain[9] in ids
    assert chain[-1] not in ids


async def test_agent_time_cache_round_trip() -> None:
    agent = AgentTime(
        active_seconds=7200,
        wall_seconds=5400,
        measured_entries=2,
        unmeasured_entries=1,
        versions=(1, 2),
        sessions=2,
        partial_view=True,
        estimate_hours=Decimal("1.25"),
        estimate_counted_hours=Decimal("0.50"),
    )
    assert AgentTime.from_cache(agent.to_cache()) == agent
