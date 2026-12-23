"""The timeline reads issues by date through the partial date indexes, with the rows it read before.

``overlaps`` was ``coalesce(start, due) <= last`` and a ``CASE`` over both
dates ``>= first``: no index could serve either, so the timeline read every
issue of the project. Now each alternative bounds one date column.

- Same rows: the old and the new conditions select the same scheduled issues
  for every combination of start, due, open or closed, and window position
  (today inside, before and after the window, open ends).
- Plans: with 3,000 undated issues and a few dozen dated ones, analyzed, the
  timeline's row read and its span read go through a date index
  (``ix_issues_project_start_date``, ``ix_issues_project_due_date`` or
  ``ix_issues_project_dated_status``), and no scan of ``issues`` reads every
  issue of the project (no sequential scan, no index scan without a
  condition, no index on the project alone). ``ANALYZE`` writes the
  statistics in place, so the plan test is ``serial``. The tables the reads
  touch are analyzed right before the probe and sequential scans are priced
  out (on a table this small the planner may rightly prefer one; the test asks
  whether the conditions *can* use the date indexes), so statistics and dead
  rows other tests left behind do not pick the plan; the probe runs under a
  statement timeout.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from sqlalchemy import and_, case, func, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from specivo.models.issue import Issue
from specivo.models.lookups import IssueStatus
from specivo.services import timeline_dates, timeline_service
from specivo.services.calendar_markers import CLOSED_CATEGORIES
from specivo.services.timeline_dates import Days, open_status_ids, overlaps, scheduled
from specivo.services.timeline_service import TimelineService
from tests.integration.timeline_world import NOW, TimelineWorld, build_timeline_world, close, dated, dec
from tests.sql_plans import plan_of, recorded

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_DATES = (None, dec(1), dec(10), dec(20), date(2027, 1, 5))


def _old_overlaps(days: Days, today: date) -> list[ColumnElement[bool]]:
    """The window conditions before the rewrite."""
    first = func.coalesce(Issue.start_date, Issue.due_date)
    still_open = and_(Issue.due_date.is_(None), IssueStatus.category.not_in(CLOSED_CATEGORIES))
    last = case(
        (still_open, func.greatest(Issue.start_date, today)), else_=func.coalesce(Issue.due_date, Issue.start_date)
    )
    parts: list[ColumnElement[bool]] = []
    if days.last is not None:
        parts.append(first <= days.last)
    if days.first is not None:
        parts.append(last >= days.first)
    return parts


async def _ids(db: AsyncSession, tw: TimelineWorld, conditions: list[ColumnElement[bool]]) -> set[int]:
    stmt = (
        select(Issue.id)
        .join(IssueStatus, IssueStatus.id == Issue.status_id)
        .where(Issue.project_id == tw.home.id, scheduled(), *conditions)
    )
    return set((await db.execute(stmt)).scalars())


async def test_the_window_selects_the_same_issues_as_before(db_session: AsyncSession) -> None:
    tw = await build_timeline_world(db_session, "TDI")
    n = 0
    for start in _DATES:
        for due in _DATES:
            if start is not None and due is not None and start > due:
                continue
            for closed in (False, True):
                n += 1
                issue = await dated(db_session, tw, f"Window {n}", start, due)
                if closed:
                    await close(db_session, tw, issue)
    windows = [
        Days(dec(5), dec(15)),
        Days(dec(12), None),
        Days(None, dec(9)),
        Days(None, None),
        Days(date(2026, 11, 1), date(2026, 11, 30)),
        Days(date(2027, 1, 1), date(2027, 2, 1)),
    ]
    open_ids = await open_status_ids(db_session)
    for today in (dec(3), dec(15), date(2026, 11, 1), date(2027, 3, 1)):
        for days in windows:
            old = await _ids(db_session, tw, _old_overlaps(days, today))
            new = await _ids(db_session, tw, overlaps(days, today, open_ids))
            assert new == old, (days, today)


async def test_bounded_date_walks_keep_the_same_top_rows(db_session: AsyncSession, monkeypatch) -> None:
    tw = await build_timeline_world(db_session, "TDC")
    for start in _DATES:
        for due in _DATES:
            if (start is None and due is None) or (start is not None and due is not None and start > due):
                continue
            await dated(db_session, tw, "Open work", start, due)
            await close(db_session, tw, await dated(db_session, tw, "Closed work", start, due))

    monkeypatch.setattr(timeline_service, "MAX_ROWS", 4)
    conditions = [Issue.project_id == tw.home.id, scheduled()]
    open_ids = await open_status_ids(db_session)
    for today in (dec(1), dec(15), date(2027, 3, 1)):
        order = timeline_dates.nearest_today(today)
        old = await TimelineService._read(db_session, conditions, order)
        candidates = timeline_dates.nearest_candidates(conditions, today, open_ids, timeline_service.MAX_ROWS)
        new = await TimelineService._read(db_session, [Issue.id.in_(candidates)], order)

        assert new == old and new[1]


async def _seed_undated(db: AsyncSession, tw: TimelineWorld, like: int, rows: int) -> None:
    columns = (
        await db.execute(
            text(
                "SELECT column_name FROM information_schema.columns WHERE table_schema = 'public'"
                " AND table_name = 'issues' AND is_generated = 'NEVER'"
                " AND column_name NOT IN ('id', 'sequence_number', 'start_date', 'due_date')"
                " ORDER BY ordinal_position"
            )
        )
    ).scalars()
    names = ", ".join(columns)
    await db.execute(
        text(
            f"INSERT INTO issues ({names}, sequence_number) SELECT {names}, 10000 + g"
            " FROM issues, generate_series(1, :rows) g WHERE id = :id"
        ),
        {"rows": rows, "id": like},
    )


#: The date indexes a bounded date read goes through (migration 0151).
_DATE_INDEXES = frozenset(
    {"ix_issues_project_start_date", "ix_issues_project_due_date", "ix_issues_project_dated_status"}
)
#: Indexes that bound issues by project alone: read through them, the timeline reads every issue of the project.
_PROJECT_ONLY_INDEXES = frozenset({"ix_issues_project_created", "ix_issues_project_id_id"})
#: The tables the timeline's reads join; analyzed before the probe.
_READ_TABLES = "issues, issue_statuses, projects, enabled_modules, issue_relations"


def _whole_reads(nodes: list[dict]) -> list[str]:
    """The plan nodes of *nodes* that read issues without a condition that bounds them (a description each)."""
    found: list[str] = []
    for node in nodes:
        kind = node.get("Node Type", "")
        if node.get("Relation Name") == "issues" and kind == "Seq Scan":
            found.append(kind)
        index = node.get("Index Name")
        on_issues = index is not None and index.startswith(("ix_issues_", "issues_"))
        if on_issues and (index in _PROJECT_ONLY_INDEXES or "Index Cond" not in node):
            found.append(f"{kind} on {index}")
    return found


@pytest.mark.serial
async def test_the_timeline_reads_through_the_date_indexes(db_session: AsyncSession) -> None:
    await db_session.execute(text("SET LOCAL statement_timeout = '60s'"))
    tw = await build_timeline_world(db_session, "TDX")
    template = await dated(db_session, tw, "Template", None, None)
    for day in range(30):
        await dated(db_session, tw, f"Dated {day}", dec(1) + timedelta(days=day), None if day % 3 else dec(28))
        await dated(db_session, tw, f"Due {day}", None, date(2026, 6, 1) + timedelta(days=day * 7))
    await _seed_undated(db_session, tw, template.id, 3000)
    await db_session.execute(text(f"ANALYZE {_READ_TABLES}"))

    timeline = TimelineService()
    with recorded(db_session, "start_date") as statements:
        await timeline.build(db_session, tw.admin, tw.home.key, now=NOW)
    dated_reads = [(sql, params) for sql, params in statements if "is_parent" in sql or "max(" in sql]
    # The span read (min / max) and the row read; the unscheduled read asks for no date and is left out.
    reads = [(sql, params) for sql, params in dated_reads if "IS NOT NULL" in sql]
    assert len(reads) >= 2
    for sql, params in reads:
        nodes = await plan_of(db_session, sql, params, seqscan_off=True)
        used = {node["Index Name"] for node in nodes if "Index Name" in node}
        assert used & _DATE_INDEXES, (used, sql)
        assert not _whole_reads(nodes), (_whole_reads(nodes), sql)
