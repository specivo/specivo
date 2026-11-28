"""Backfill of the agent marker on past time entries, against the database.

Entries and audit rows get explicit creation times: inside a test everything
shares one transaction, so ``now()`` would put every row at the same instant.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import delete, inspect, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.cli.backfill_time_entry_source import build_parser, summary_lines
from specivo.models.agent_session import AgentSession
from specivo.models.auth import ApiKey
from specivo.models.issue import Issue, IssueRefAlias
from specivo.models.project import Project, ProjectKeyAlias
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.time_entry import TimeEntry, TimeEntryActivity
from specivo.models.user import User
from specivo.services import time_entry_backfill as backfill_module
from specivo.services.api_key_service import ApiKeyService
from specivo.services.time_entry_backfill import BackfillCounts, _Scope, backfill_time_entry_sources
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.time_entry import TimeEntryActivityFactory, TimeEntryFactory
from tests.factories.user import ServiceAccountFactory, UserFactory

pytestmark = [pytest.mark.service]

# An hour ago, whole seconds: inside the audit table's current partitions.
T0 = (datetime.now(UTC) - timedelta(hours=1)).replace(microsecond=0)


@dataclass
class World:
    person: User
    other: User
    bot: User
    project: Project
    issue: Issue
    activity: TimeEntryActivity
    key: ApiKey
    agent_session: AgentSession


@pytest_asyncio.fixture
async def world(db_session: AsyncSession) -> World:
    status = StatusFactory.build(name="Tbf Open")
    db_session.add(status)
    await db_session.flush()
    tracker = TrackerFactory.build(name="Tbf Task", default_status_id=status.id)
    priority = PriorityFactory.build(name="Tbf Normal")
    project = ProjectFactory.build(key="TBF", identifier="tbf")
    person = UserFactory.build(login="tbf_person", status="active")
    other = UserFactory.build(login="tbf_other", status="active")
    bot = ServiceAccountFactory.build(login="tbf_bot", status="active")
    activity = TimeEntryActivityFactory.build(name="Tbf Development")
    db_session.add_all([tracker, priority, project, person, other, bot, activity])
    await db_session.flush()
    issue = IssueFactory.build(
        project_id=project.id,
        project_key=project.key,
        tracker_id=tracker.id,
        status_id=status.id,
        priority_id=priority.id,
        author_id=person.id,
        subject="Tbf issue",
    )
    db_session.add(issue)
    await db_session.flush()
    key, _ = await ApiKeyService().create_key(db_session, user_id=person.id, name="tbf-key")
    agent_session = AgentSession(api_key_id=key.id, user_id=person.id, client_type="mcp", client_name="claude-code")
    db_session.add(agent_session)
    await db_session.commit()
    return World(person, other, bot, project, issue, activity, key, agent_session)


def _factory(session: AsyncSession) -> Any:
    """A session factory that hands out the test's rolled-back session."""

    @asynccontextmanager
    async def _session() -> AsyncIterator[AsyncSession]:
        yield session

    return _session


async def _entry(
    db: AsyncSession,
    w: World,
    *,
    at: datetime = T0,
    hours: str = "1.50",
    user: User | None = None,
    issue: Issue | None = None,
    source: str = "manual",
    comments: str = "Worked on it",
) -> TimeEntry:
    entry = TimeEntryFactory.build(
        project_id=w.project.id,
        issue_id=issue.id if issue else None,
        user_id=(user or w.person).id,
        activity_id=w.activity.id,
        hours=Decimal(hours),
        comments=comments,
        spent_on=date(2026, 11, 12),
        source=source,
        created_at=at,
        updated_at=at + timedelta(days=1),
    )
    db.add(entry)
    await db.flush()
    return entry


async def _audit(
    db: AsyncSession,
    w: World,
    *,
    at: datetime = T0,
    user: User | None = None,
    event_type: str = "time_logged",
    session_id: int | None = -1,
    omit: tuple[str, ...] = (),
    **details: Any,
) -> SecurityAuditLog:
    payload = {"tool": "log_time", "source": "mcp", "project_key": w.project.key, "hours": "1.5", "issue_ref": None}
    payload.update(details)
    for name in omit:
        payload.pop(name)
    row = SecurityAuditLog(
        event_type=event_type,
        user_id=(user or w.person).id,
        project_id=w.project.id,
        agent_session_id=w.agent_session.id if session_id == -1 else session_id,
        details=payload,
        created_at=at,
    )
    db.add(row)
    await db.flush()
    return row


async def _run(db: AsyncSession, **kw: Any) -> BackfillCounts:
    # The run commits or rolls back each batch's transaction, so the setup must be committed first.
    await db.commit()
    counts = await backfill_time_entry_sources(_factory(db), **kw)
    return counts


async def _state(db: AsyncSession, entry: TimeEntry) -> tuple:
    entry_id = inspect(entry).identity[0]  # no refresh: a dry run's rollback expired the instance
    row = (
        await db.execute(
            select(
                TimeEntry.source,
                TimeEntry.agent_session_id,
                TimeEntry.api_key_id,
                TimeEntry.hours,
                TimeEntry.spent_on,
                TimeEntry.comments,
                TimeEntry.user_id,
                TimeEntry.issue_id,
                TimeEntry.created_at,
                TimeEntry.updated_at,
            ).where(TimeEntry.id == entry_id)
        )
    ).one()
    return tuple(row)


async def test_unique_match_is_marked_and_nothing_else_changes(db_session: AsyncSession, world: World) -> None:
    entry = await _entry(db_session, world, issue=world.issue)
    await _audit(db_session, world, issue_ref=world.issue.display_key)
    before = await _state(db_session, entry)
    session_id, key_id = world.agent_session.id, world.key.id

    counts = await _run(db_session, apply=True)

    after = await _state(db_session, entry)
    assert (counts.examined, counts.matched, counts.marked) == (1, 1, 1)
    assert after[:3] == ("mcp", session_id, key_id)
    assert after[3:] == before[3:]  # hours, date, comments, author, issue, created_at, updated_at


async def test_dry_run_writes_nothing(db_session: AsyncSession, world: World) -> None:
    entry = await _entry(db_session, world)
    await _audit(db_session, world)
    before = await _state(db_session, entry)

    counts = await _run(db_session)

    assert (counts.examined, counts.matched, counts.marked) == (1, 1, 0)
    assert await _state(db_session, entry) == before


async def test_second_run_is_a_no_op(db_session: AsyncSession, world: World) -> None:
    entry = await _entry(db_session, world)
    await _audit(db_session, world)
    await _run(db_session, apply=True)
    marked = await _state(db_session, entry)

    again = await _run(db_session, apply=True)

    assert (again.examined, again.matched, again.marked) == (0, 0, 0)
    assert await _state(db_session, entry) == marked


async def test_two_candidate_entries_are_skipped(db_session: AsyncSession, world: World) -> None:
    # A timer stop names project and hours only; two such entries in one second cannot be told apart.
    first = await _entry(db_session, world)
    second = await _entry(db_session, world)
    await _audit(db_session, world, tool="timer", op="stop", hours="1.50", omit=("issue_ref",))

    counts = await _run(db_session, apply=True)

    assert (counts.examined, counts.ambiguous, counts.marked) == (2, 2, 0)
    assert (await _state(db_session, first))[0] == "manual"
    assert (await _state(db_session, second))[0] == "manual"


async def test_two_audit_rows_for_one_entry_are_skipped(db_session: AsyncSession, world: World) -> None:
    entry = await _entry(db_session, world)
    await _audit(db_session, world)
    await _audit(db_session, world, at=T0 + timedelta(seconds=1))

    counts = await _run(db_session, apply=True)

    assert counts.ambiguous == 1
    assert (await _state(db_session, entry))[0] == "manual"


async def test_parallel_entries_told_apart_by_details_are_both_marked(db_session: AsyncSession, world: World) -> None:
    on_issue = await _entry(db_session, world, issue=world.issue, hours="0.25")
    on_project = await _entry(db_session, world)
    await _audit(db_session, world, hours="0.25", issue_ref=world.issue.display_key.lower())
    await _audit(db_session, world)

    counts = await _run(db_session, apply=True)

    assert (counts.matched, counts.marked) == (2, 2)
    assert (await _state(db_session, on_issue))[0] == "mcp"
    assert (await _state(db_session, on_project))[0] == "mcp"


async def test_issue_moved_since_matches_by_its_former_key(db_session: AsyncSession, world: World) -> None:
    entry = await _entry(db_session, world, issue=world.issue)
    db_session.add(IssueRefAlias(old_project_key="GONE", old_sequence_number=9, issue_id=world.issue.id))
    await _audit(db_session, world, issue_ref="GONE-9")

    counts = await _run(db_session, apply=True)

    assert counts.matched == 1
    assert (await _state(db_session, entry))[0] == "mcp"


async def test_refusal_rows_do_not_match(db_session: AsyncSession, world: World) -> None:
    # A failed call rolls back with its time_logged row; what stays is a refusal of another type.
    entry = await _entry(db_session, world)
    await _audit(db_session, world, event_type="access_denied")

    counts = await _run(db_session, apply=True)

    assert (counts.without_audit_row, counts.marked) == (1, 0)
    assert (await _state(db_session, entry))[0] == "manual"


async def test_other_tools_do_not_match(db_session: AsyncSession, world: World) -> None:
    entry = await _entry(db_session, world)
    await _audit(db_session, world, tool="log_ai_usage")

    counts = await _run(db_session, apply=True)

    assert counts.without_audit_row == 1
    assert (await _state(db_session, entry))[0] == "manual"


async def test_entry_outside_the_window_is_skipped(db_session: AsyncSession, world: World) -> None:
    entry = await _entry(db_session, world)
    await _audit(db_session, world, at=T0 + timedelta(seconds=2))

    counts = await _run(db_session, apply=True)

    assert counts.without_audit_row == 1
    assert (await _state(db_session, entry))[0] == "manual"


async def test_other_users_call_does_not_match(db_session: AsyncSession, world: World) -> None:
    entry = await _entry(db_session, world)
    await _audit(db_session, world, user=world.other)

    counts = await _run(db_session, apply=True)

    assert counts.without_audit_row == 1
    assert (await _state(db_session, entry))[0] == "manual"


async def test_disagreeing_hours_are_left_alone(db_session: AsyncSession, world: World) -> None:
    entry = await _entry(db_session, world, hours="2.00")  # edited after it was logged
    await _audit(db_session, world)

    counts = await _run(db_session, apply=True)

    assert (counts.disagreeing, counts.marked) == (1, 0)
    assert (await _state(db_session, entry))[0] == "manual"


async def test_marked_imported_and_service_account_entries_are_not_examined(
    db_session: AsyncSession, world: World
) -> None:
    api_entry = await _entry(db_session, world, source="api", at=T0 - timedelta(minutes=10))
    imported = await _entry(db_session, world, source="import", at=T0 - timedelta(minutes=20))
    bot_entry = await _entry(db_session, world, user=world.bot, at=T0 - timedelta(minutes=30))
    for entry, user in ((api_entry, None), (imported, None), (bot_entry, world.bot)):
        await _audit(db_session, world, at=entry.created_at, user=user)
    before = [await _state(db_session, e) for e in (api_entry, imported, bot_entry)]

    counts = await _run(db_session, apply=True)

    assert counts.examined == 0
    assert [await _state(db_session, e) for e in (api_entry, imported, bot_entry)] == before


async def test_audit_row_fitting_an_already_marked_entry_too_is_ambiguous(
    db_session: AsyncSession, world: World
) -> None:
    entry = await _entry(db_session, world)
    await _entry(db_session, world, source="mcp")
    await _audit(db_session, world)

    counts = await _run(db_session, apply=True)

    assert counts.ambiguous == 1
    assert (await _state(db_session, entry))[0] == "manual"


async def test_deleted_agent_session_marks_source_only(db_session: AsyncSession, world: World) -> None:
    entry = await _entry(db_session, world)
    await _audit(db_session, world)
    await db_session.execute(delete(AgentSession).where(AgentSession.id == world.agent_session.id))

    await _run(db_session, apply=True)

    assert (await _state(db_session, entry))[:3] == ("mcp", None, None)


async def test_audit_row_without_session_marks_source_only(db_session: AsyncSession, world: World) -> None:
    entry = await _entry(db_session, world)
    await _audit(db_session, world, session_id=None)

    await _run(db_session, apply=True)

    assert (await _state(db_session, entry))[:3] == ("mcp", None, None)


async def test_date_range_limits_the_examined_entries(db_session: AsyncSession, world: World) -> None:
    yesterday = T0 - timedelta(days=1)
    old = await _entry(db_session, world, at=yesterday)
    await _audit(db_session, world, at=yesterday)
    new = await _entry(db_session, world)
    await _audit(db_session, world)

    counts = await _run(db_session, apply=True, since=T0.date(), until=T0.date())

    assert (counts.examined, counts.marked) == (1, 1)
    assert (await _state(db_session, old))[0] == "manual"
    assert (await _state(db_session, new))[0] == "mcp"


async def test_small_batches_cover_every_entry(db_session: AsyncSession, world: World) -> None:
    entries = []
    for n in range(5):
        at = T0 - timedelta(minutes=n)
        entries.append(await _entry(db_session, world, at=at))
        await _audit(db_session, world, at=at)

    counts = await _run(db_session, apply=True, batch_size=2)

    assert (counts.batches, counts.examined, counts.marked) == (3, 5, 5)


def test_summary_prints_counts_only() -> None:
    counts = BackfillCounts(examined=7, matched=3, ambiguous=1, disagreeing=1, without_audit_row=2, marked=3)
    dry = summary_lines(counts, apply=False)
    assert dry[0].endswith(" 7") and dry[1].endswith(" 3") and dry[4].endswith(" 2")
    assert "Dry run" in dry[-1]
    assert summary_lines(counts, apply=True)[-1].endswith(" 3")


def test_the_command_defaults_to_a_dry_run() -> None:
    assert build_parser().parse_args([]).apply is False
    assert build_parser().parse_args(["--apply"]).apply is True
    with pytest.raises(SystemExit):
        build_parser().parse_args(["--apply", "--dry-run"])


async def test_dry_run_transaction_refuses_writes(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry = await _entry(db_session, world)
    await _audit(db_session, world)
    real = backfill_module.process_group
    entry_id = entry.id

    async def writing_group(session: AsyncSession, *args: Any, **kw: Any) -> Any:
        result = await real(session, *args, **kw)
        await session.execute(update(TimeEntry).where(TimeEntry.id == entry_id).values(comments="changed"))
        return result

    monkeypatch.setattr(backfill_module, "process_group", writing_group)
    with pytest.raises(DBAPIError, match="read-only"):
        await _run(db_session)


async def test_dry_run_never_marks(db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await _entry(db_session, world)
    await _audit(db_session, world)

    async def refuse(*_args: Any, **_kw: Any) -> int:
        raise AssertionError("a dry run must not mark")

    monkeypatch.setattr(backfill_module, "_mark", refuse)
    counts = await _run(db_session)
    assert counts.matched == 1


async def test_neighbour_outside_the_date_range_still_makes_it_ambiguous(
    db_session: AsyncSession, world: World
) -> None:
    midnight = datetime.combine(T0.date(), datetime.min.time(), tzinfo=UTC)
    inside = await _entry(db_session, world, at=midnight)
    await _entry(db_session, world, at=midnight - timedelta(milliseconds=500))  # the day before
    await _audit(db_session, world, at=midnight)

    counts = await _run(db_session, apply=True, since=T0.date(), until=T0.date())

    assert (counts.examined, counts.ambiguous, counts.marked) == (1, 1, 0)
    assert (await _state(db_session, inside))[0] == "manual"


async def test_former_project_key_matches(db_session: AsyncSession, world: World) -> None:
    entry = await _entry(db_session, world)
    db_session.add(ProjectKeyAlias(old_key="TBFOLD", project_id=world.project.id, renamed_by_id=world.person.id))
    await _audit(db_session, world, project_key="tbfold")

    counts = await _run(db_session, apply=True)

    assert counts.matched == 1
    assert (await _state(db_session, entry))[0] == "mcp"


async def test_timer_stop_row_matches_an_entry_on_an_issue(db_session: AsyncSession, world: World) -> None:
    entry = await _entry(db_session, world, issue=world.issue, hours="0.75")
    await _audit(db_session, world, tool="timer", op="stop", hours="0.75", omit=("issue_ref",))
    session_id = world.agent_session.id

    counts = await _run(db_session, apply=True)

    assert counts.matched == 1
    assert (await _state(db_session, entry))[:2] == ("mcp", session_id)


async def test_groups_are_not_cut_between_rows_closer_than_two_windows(db_session: AsyncSession, world: World) -> None:
    # Both rows fit the one entry. Cut into two groups of one, each group alone would see a unique match.
    entry = await _entry(db_session, world)
    await _audit(db_session, world)
    await _audit(db_session, world, at=T0 + timedelta(seconds=1))

    counts = await _run(db_session, apply=True, batch_size=1)

    assert (counts.batches, counts.ambiguous, counts.marked) == (1, 1, 0)
    assert (await _state(db_session, entry))[0] == "manual"


async def test_entry_changed_after_matching_is_not_marked(db_session: AsyncSession, world: World) -> None:
    entry = await _entry(db_session, world)
    audit = await _audit(db_session, world)
    await db_session.commit()
    facts, _ = await backfill_module._neighbours(db_session, [backfill_module._audit_from_row(audit)], _Scope())
    await db_session.execute(update(TimeEntry).where(TimeEntry.id == entry.id).values(hours=Decimal("3.00")))

    marked = await backfill_module._mark(db_session, facts, {entry.id: backfill_module._audit_from_row(audit)})

    assert marked == 0
    assert (await _state(db_session, entry))[0] == "manual"


async def test_chunked_statements_give_the_same_result(
    db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(backfill_module, "_VALUES_CHUNK", 1)
    entries = []
    for n in range(3):
        at = T0 - timedelta(minutes=n)
        entries.append(await _entry(db_session, world, at=at))
        await _audit(db_session, world, at=at)
    await _entry(db_session, world, at=T0 - timedelta(minutes=5))
    await _entry(db_session, world, at=T0 - timedelta(minutes=5))
    await _audit(db_session, world, at=T0 - timedelta(minutes=5))

    counts = await _run(db_session, apply=True)

    assert (counts.matched, counts.ambiguous, counts.marked) == (3, 2, 3)
