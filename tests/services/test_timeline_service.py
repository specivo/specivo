"""Project timeline against the database: shapes, grouping and order, dependencies, filters, visibility, limits.

The world is ``tests/integration/timeline_world.py``; "now" is fixed at
2026-12-02T18:00Z (3 Dec in Bangkok). Visibility runs with two non-admin
members, and hidden issues are checked to be absent from the whole answer
(rows, dependencies and unscheduled), by key and by title.
"""

from __future__ import annotations

import json
from datetime import date

import pytest
from sqlalchemy import delete, insert, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.exceptions import NotFoundError, ValidationError
from specivo.core.time_window import TimeWindow, parse_window
from specivo.models.issue import Issue
from specivo.models.project import EnabledModule
from specivo.models.relation import IssueRelation
from specivo.models.user import User
from specivo.models.version import Version
from specivo.services import acting_principal, calendar_service, issue_service, timeline_service
from specivo.services.api_key_scope import ProjectScope, bound_scope
from specivo.services.calendar_access import query_readable, readable_issues_clause, resolve_scope
from specivo.services.calendar_model import (
    DUE_AFTER_VERSION,
    OVERDUE,
    SCOPE_PROJECT,
    STARTS_BEFORE_PREDECESSOR_ENDS,
    VERSION_OVERDUE,
    CalendarQuery,
    CalendarScope,
)
from specivo.services.timeline_service import MAX_ROWS, Timeline, TimelineFilters, TimelineService
from specivo.testing.sql_recorder import recorded_statements
from tests.factories.user import ServiceAccountFactory
from tests.integration.calendar_world import member
from tests.integration.timeline_world import (
    NOW,
    TimelineWorld,
    build_timeline_world,
    bulk_issues,
    close,
    dated,
    dec,
    precedes,
)

pytestmark = [
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.service,
    pytest.mark.usefixtures("pinned_lookup_cache"),
]

_timeline = TimelineService()
DECEMBER = ("2026-12-01", "2026-12-31")
GROUPS = ("version", "assignee", "parent", "none")


@pytest.fixture
async def tw(db_session: AsyncSession) -> TimelineWorld:
    return await build_timeline_world(db_session, "TLS")


async def read(
    db: AsyncSession,
    tw: TimelineWorld,
    reader: User,
    group: str | None = None,
    window: tuple[str | None, str | None] = DECEMBER,
    **filters: str,
) -> Timeline:
    parsed = parse_window(window[0], window[1], tz=reader.timezone)
    return await _timeline.build(db, reader, tw.home.key, TimelineFilters(window=parsed, **filters), group, now=NOW)


def refs(rows) -> list[str]:
    return [row.ref for row in rows]


def row_of(timeline: Timeline, issue: Issue):
    (found,) = [row for row in timeline.rows + timeline.unscheduled if row.ref == issue.display_key]
    return found


def dump(timeline: Timeline) -> str:
    return json.dumps(timeline.as_dict(), default=str)


# ---------------------------------------------------------------------------
# Shapes
# ---------------------------------------------------------------------------


async def test_each_shape_and_the_unscheduled(db_session: AsyncSession, tw: TimelineWorld) -> None:
    bar = await dated(db_session, tw, "Design the schema", dec(2), dec(6))
    milestone = await dated(db_session, tw, "Release notes", None, dec(8))
    open_ended = await dated(db_session, tw, "Research caching", dec(3), None)
    loose = await dated(db_session, tw, "Write the FAQ", None, None)

    timeline = await read(db_session, tw, tw.alex, group="none")

    assert {r.ref: r.shape for r in timeline.rows} == {
        bar.display_key: "bar",
        milestone.display_key: "milestone",
        open_ended.display_key: "open",
    }
    assert refs(timeline.unscheduled) == [loose.display_key]
    assert timeline.unscheduled[0].shape is None
    # Rows are in date order (first date: start, else due).
    assert refs(timeline.rows) == [bar.display_key, open_ended.display_key, milestone.display_key]
    assert [g.key for g in timeline.groups] == ["all"]
    assert all(r.group == "all" for r in timeline.rows)
    assert timeline.truncated is False and timeline.unscheduled_truncated is False


async def test_row_fields_and_markers(db_session: AsyncSession, tw: TimelineWorld) -> None:
    late = await dated(db_session, tw, "Export invoices", dec(1), dec(10), fixed_version_id=tw.v19.id, done_ratio=40)
    overdue = await dated(db_session, tw, "Renew the domain", None, dec(1))

    timeline = await read(db_session, tw, tw.alex)

    row = row_of(timeline, late)
    assert row.title == "Export invoices"
    assert row.url == f"/issue/{late.display_key}/"
    assert (row.start, row.due, row.done_ratio, row.closed) == (dec(1), dec(10), 40, False)
    assert row.lock_version == late.lock_version
    assert [m.code for m in row.markers] == [DUE_AFTER_VERSION]
    assert [m.code for m in row_of(timeline, overdue).markers] == [OVERDUE]
    assert timeline.today == dec(3)  # Bangkok
    assert timeline.timezone == "Asia/Bangkok"


# ---------------------------------------------------------------------------
# Grouping and order
# ---------------------------------------------------------------------------


async def test_group_by_version_orders_groups_by_date_with_none_last(
    db_session: AsyncSession, tw: TimelineWorld
) -> None:
    in_20 = await dated(db_session, tw, "Late feature", dec(1), dec(18), fixed_version_id=tw.v20.id)
    in_19b = await dated(db_session, tw, "Second in 1.9", dec(5), dec(7), fixed_version_id=tw.v19.id)
    in_19a = await dated(db_session, tw, "First in 1.9", dec(2), dec(6), fixed_version_id=tw.v19.id)
    in_backlog = await dated(db_session, tw, "Someday", None, dec(9), fixed_version_id=tw.backlog.id)
    no_version = await dated(db_session, tw, "Unplanned", dec(1), dec(2))

    timeline = await read(db_session, tw, tw.alex)

    assert [(g.key, g.label) for g in timeline.groups] == [
        (f"version:{tw.v19.id}", "1.9"),
        (f"version:{tw.v20.id}", "2.0"),
        (f"version:{tw.backlog.id}", "Backlog"),
        ("none", None),
    ]
    assert refs(timeline.rows) == [
        in_19a.display_key,
        in_19b.display_key,
        in_20.display_key,
        in_backlog.display_key,
        no_version.display_key,
    ]
    assert row_of(timeline, in_19b).group == f"version:{tw.v19.id}"
    assert row_of(timeline, no_version).group == "none"


async def test_group_by_assignee_puts_unassigned_last(db_session: AsyncSession, tw: TimelineWorld) -> None:
    unassigned = await dated(db_session, tw, "Nobody yet", dec(1), dec(2))
    for_priya = await dated(db_session, tw, "Priya's task", dec(3), dec(4), assignee=tw.priya)
    for_alex = await dated(db_session, tw, "Alex's task", dec(5), dec(6), assignee=tw.alex)

    timeline = await read(db_session, tw, tw.alex, group="assignee")

    assert [(g.key, g.label) for g in timeline.groups] == [
        (f"user:{tw.alex.login}", "Alex Tan"),
        (f"user:{tw.priya.login}", "Priya Shah"),
        ("none", None),
    ]
    assert refs(timeline.rows) == [for_alex.display_key, for_priya.display_key, unassigned.display_key]


async def test_an_assignee_the_reader_may_not_list_is_grouped_as_other(
    db_session: AsyncSession, tw: TimelineWorld
) -> None:
    unassigned = await dated(db_session, tw, "Nobody yet", dec(1), dec(2))
    theirs = await dated(db_session, tw, "Assigned elsewhere", dec(3), dec(4))
    await db_session.execute(update(Issue).where(Issue.id == theirs.id).values(assigned_to_id=tw.omar.id))
    await db_session.commit()

    priya = await read(db_session, tw, tw.priya, group="assignee")
    assert [(g.key, g.label) for g in priya.groups] == [("other", None), ("none", None)]
    assert refs(priya.rows) == [theirs.display_key, unassigned.display_key]
    text = dump(priya)
    assert tw.omar.login not in text and "Omar Haddad" not in text

    # Alex lists everyone (his role's default): Omar is named.
    alex = await read(db_session, tw, tw.alex, group="assignee")
    assert [g.key for g in alex.groups] == [f"user:{tw.omar.login}", "none"]


# ---------------------------------------------------------------------------
# A row's own assignee and version
# ---------------------------------------------------------------------------


async def test_a_child_names_its_own_assignee_and_version(db_session: AsyncSession, tw: TimelineWorld) -> None:
    parent = await dated(db_session, tw, "Launch", None, None, assignee=tw.alex, fixed_version_id=tw.v19.id)
    child = await dated(
        db_session, tw, "Press kit", dec(2), dec(5), parent=parent, assignee=tw.priya, fixed_version_id=tw.v20.id
    )
    loose = await dated(db_session, tw, "Write the FAQ", None, None, assignee=tw.priya)

    timeline = await read(db_session, tw, tw.alex, group="assignee")

    # The child is listed in its parent's group (Alex), and still names Priya and 2.0 itself.
    assert row_of(timeline, child).group == f"user:{tw.alex.login}"
    assert row_of(timeline, child).assignee.as_dict() == {"login": tw.priya.login, "name": "Priya Shah"}
    assert row_of(timeline, child).version.as_dict() == {"id": tw.v20.id, "name": "2.0"}
    assert row_of(timeline, parent).assignee.login == tw.alex.login
    assert row_of(timeline, parent).version.name == "1.9"
    # Unscheduled rows carry them too; no assignee or version is null.
    assert row_of(timeline, loose).assignee.login == tw.priya.login
    assert row_of(timeline, loose).version is None
    body = timeline.as_dict()
    (shown,) = [r for r in body["rows"] if r["ref"] == child.display_key]
    assert shown["assignee"] == {"login": tw.priya.login, "name": "Priya Shah"}
    assert shown["version"] == {"id": tw.v20.id, "name": "2.0"}


async def test_a_hidden_assignee_and_an_unreadable_version_are_not_named(
    db_session: AsyncSession, tw: TimelineWorld
) -> None:
    elsewhere = Version(project_id=tw.world.hidden.id, name="Hidden 3.1", status="open", sharing="system")
    db_session.add(elsewhere)
    await db_session.flush()
    theirs = await dated(db_session, tw, "Assigned elsewhere", dec(3), dec(4))
    await db_session.execute(
        update(Issue).where(Issue.id == theirs.id).values(assigned_to_id=tw.omar.id, fixed_version_id=elsewhere.id)
    )
    await db_session.commit()

    priya = await read(db_session, tw, tw.priya)
    row = row_of(priya, theirs)
    assert row.assignee is None
    assert row.version is None
    text = dump(priya)
    assert tw.omar.login not in text and "Omar Haddad" not in text and "Hidden 3.1" not in text

    # Positive control: an administrator may list Omar and read the other project.
    admin = row_of(await read(db_session, tw, tw.admin), theirs)
    assert admin.assignee is not None and admin.assignee.login == tw.omar.login
    assert admin.version is not None and admin.version.name == "Hidden 3.1"


async def test_group_by_parent_lists_parents_before_children(db_session: AsyncSession, tw: TimelineWorld) -> None:
    standalone = await dated(db_session, tw, "Standalone", dec(1), dec(1))
    epic = await dated(db_session, tw, "Payments epic", None, None)
    refund = await dated(db_session, tw, "Refund flow", dec(12), dec(15), parent=epic)
    card = await dated(db_session, tw, "Card form", dec(9), dec(11), parent=epic)
    await db_session.refresh(epic)
    assert (epic.start_date, epic.due_date) == (dec(9), dec(15))  # derived from the children

    timeline = await read(db_session, tw, tw.alex, group="parent")

    assert [(g.key, g.label) for g in timeline.groups] == [(epic.display_key, "Payments epic"), ("none", None)]
    assert refs(timeline.rows) == [epic.display_key, card.display_key, refund.display_key, standalone.display_key]
    assert row_of(timeline, card).parent == epic.display_key
    assert row_of(timeline, epic).parent is None


async def test_a_parent_precedes_its_children_across_groups(db_session: AsyncSession, tw: TimelineWorld) -> None:
    early = await dated(db_session, tw, "In 1.9", dec(1), dec(2), fixed_version_id=tw.v19.id)
    epic = await dated(db_session, tw, "Checkout epic", None, None, fixed_version_id=tw.v20.id)
    child = await dated(db_session, tw, "Checkout step", dec(3), dec(5), parent=epic, fixed_version_id=tw.v19.id)
    grandchild = await dated(db_session, tw, "Checkout detail", dec(4), dec(5), parent=child)

    for group in ("version", "assignee", "none"):
        timeline = await read(db_session, tw, tw.alex, group=group)
        order = refs(timeline.rows)
        assert order.index(epic.display_key) < order.index(child.display_key) < order.index(grandchild.display_key)
        # The tree is listed whole, in its top row's group.
        assert row_of(timeline, child).group == row_of(timeline, epic).group
    by_version = await read(db_session, tw, tw.alex)
    assert refs(by_version.rows) == [early.display_key, epic.display_key, child.display_key, grandchild.display_key]


async def test_parent_is_derived_and_not_editable(db_session: AsyncSession, tw: TimelineWorld) -> None:
    epic = await dated(db_session, tw, "Payments epic", None, None)
    child = await dated(db_session, tw, "Card form", dec(9), dec(11), parent=epic)

    timeline = await read(db_session, tw, tw.alex)

    parent_row, child_row = row_of(timeline, epic), row_of(timeline, child)
    assert (parent_row.derived, parent_row.editable) == (True, False)
    assert (child_row.derived, child_row.editable) == (False, True)


# ---------------------------------------------------------------------------
# Editable
# ---------------------------------------------------------------------------


async def test_closed_issues_are_listed_and_not_editable(db_session: AsyncSession, tw: TimelineWorld) -> None:
    done = await dated(db_session, tw, "Old migration", dec(4), dec(5))
    await close(db_session, tw, done)
    open_one = await dated(db_session, tw, "Current work", dec(4), dec(6))

    timeline = await read(db_session, tw, tw.alex)

    assert (row_of(timeline, done).closed, row_of(timeline, done).editable) == (True, False)
    assert row_of(timeline, done).markers == ()
    assert row_of(timeline, open_one).editable is True


async def test_a_member_without_edit_issues_gets_nothing_editable(db_session: AsyncSession, tw: TimelineWorld) -> None:
    await dated(db_session, tw, "Current work", dec(4), dec(6))
    await dated(db_session, tw, "Undated", None, None)

    timeline = await read(db_session, tw, tw.priya)

    assert timeline.rows and timeline.unscheduled
    assert not any(row.editable for row in timeline.rows + timeline.unscheduled)


async def test_an_agent_edits_only_what_its_person_could(db_session: AsyncSession, tw: TimelineWorld) -> None:
    issue = await dated(db_session, tw, "Current work", dec(4), dec(6))
    agent = ServiceAccountFactory.build(login="tls_agent", status="active")
    db_session.add(agent)
    await db_session.flush()
    await member(db_session, agent, tw.home, ["view_issues", "edit_issues"])

    # Working for Priya, who may not edit: nothing is editable.
    for_priya = acting_principal.ActingPrincipal(actor_id=agent.id, on_behalf_of_id=tw.priya.id)
    with acting_principal.bound(for_priya):
        assert row_of(await read(db_session, tw, agent), issue).editable is False
    # Working for Alex, who may: editable.
    for_alex = acting_principal.ActingPrincipal(actor_id=agent.id, on_behalf_of_id=tw.alex.id)
    with acting_principal.bound(for_alex):
        assert row_of(await read(db_session, tw, agent), issue).editable is True
    # Working for Alex, but on an issue Alex may not see (private, the agent's own, not his): not even shown.
    private = await dated(db_session, tw, "Private plan", dec(4), dec(6), private=True)
    await db_session.execute(update(Issue).where(Issue.id == private.id).values(assigned_to_id=agent.id))
    await db_session.commit()
    with acting_principal.bound(for_alex):
        timeline = await read(db_session, tw, agent)
    assert private.display_key not in {row.ref for row in timeline.rows + timeline.unscheduled}


# ---------------------------------------------------------------------------
# Dependencies
# ---------------------------------------------------------------------------


async def test_dependency_violation_with_delay_zero_two_and_none(db_session: AsyncSession, tw: TimelineWorld) -> None:
    pred = await dated(db_session, tw, "Lay the foundation", dec(1), dec(10))
    cases = {
        # (delay, successor start): violated — the successor may start the day after due + delay.
        "zero_bad": (0, dec(10), True),
        "zero_ok": (0, dec(11), False),
        "two_bad": (2, dec(12), True),
        "two_ok": (2, dec(13), False),
        "none_bad": (None, dec(10), True),
        "none_ok": (None, dec(11), False),
    }
    made = {}
    for name, (delay, start, _violated) in cases.items():
        made[name] = await dated(db_session, tw, f"Successor {name}", start, dec(20))
        await precedes(db_session, pred, made[name], delay)
    # A closed successor is never violated.
    done = await dated(db_session, tw, "Closed successor", dec(2), dec(20))
    await precedes(db_session, pred, done, 0)
    await close(db_session, tw, done)

    timeline = await read(db_session, tw, tw.alex)

    found = {(d.predecessor, d.successor): (d.delay, d.violated) for d in timeline.dependencies}
    expected = {(pred.display_key, made[n].display_key): (c[0], c[2]) for n, c in cases.items()}
    expected[(pred.display_key, done.display_key)] = (0, False)
    assert found == expected


async def test_dependency_needs_both_ends_as_rows(db_session: AsyncSession, tw: TimelineWorld) -> None:
    pred = await dated(db_session, tw, "In window", dec(1), dec(5))
    later = await dated(db_session, tw, "Next year", date(2027, 3, 1), date(2027, 3, 5))
    await precedes(db_session, pred, later)

    timeline = await read(db_session, tw, tw.alex)

    assert later.display_key not in refs(timeline.rows)
    assert timeline.dependencies == []


# ---------------------------------------------------------------------------
# Visibility
# ---------------------------------------------------------------------------


async def test_a_private_successor_is_absent_for_another_member(db_session: AsyncSession, tw: TimelineWorld) -> None:
    pred = await dated(db_session, tw, "Lay the foundation", dec(1), dec(6), assignee=tw.priya)
    secret = await dated(db_session, tw, "Quiet harbour plan", dec(3), dec(8), assignee=tw.alex, private=True)
    secret_loose = await dated(db_session, tw, "Sealed vendor list", None, None, assignee=tw.alex, private=True)
    await precedes(db_session, pred, secret, 0)

    priya = await read(db_session, tw, tw.priya)
    assert refs(priya.rows) == [pred.display_key]
    assert priya.dependencies == []
    assert priya.unscheduled == []
    text = dump(priya)
    for hidden in (secret, secret_loose):
        assert hidden.display_key not in text and hidden.subject not in text

    # Alex sees his private issues, the dependency and its violation (start 3 Dec before due 6 Dec).
    alex = await read(db_session, tw, tw.alex)
    assert set(refs(alex.rows)) == {pred.display_key, secret.display_key}
    assert refs(alex.unscheduled) == [secret_loose.display_key]
    (dep,) = alex.dependencies
    assert (dep.predecessor, dep.successor, dep.violated) == (pred.display_key, secret.display_key, True)
    assert [m.code for m in row_of(alex, secret).markers] == [STARTS_BEFORE_PREDECESSOR_ENDS]


async def test_a_hidden_parent_is_not_named(db_session: AsyncSession, tw: TimelineWorld) -> None:
    secret_parent = await dated(db_session, tw, "Quiet harbour plan", None, None, assignee=tw.alex, private=True)
    child = await dated(db_session, tw, "Public child", dec(3), dec(5), parent=secret_parent)

    priya = await read(db_session, tw, tw.priya, group="parent")

    assert refs(priya.rows) == [child.display_key]
    assert priya.rows[0].parent is None and priya.rows[0].group == "none"
    text = dump(priya)
    assert secret_parent.display_key not in text and secret_parent.subject not in text


async def test_hidden_issues_do_not_count_towards_the_cap(db_session: AsyncSession, tw: TimelineWorld) -> None:
    like = await dated(db_session, tw, "Template", dec(1), dec(2))
    await bulk_issues(db_session, tw, like, MAX_ROWS - 1)
    hidden_ids = await bulk_issues(db_session, tw, like, 20, start=5000)
    await db_session.execute(update(Issue).where(Issue.id.in_(hidden_ids)).values(is_private=True))
    await db_session.commit()
    year = ("2026-01-01", "2026-12-31")

    priya = await read(db_session, tw, tw.priya, window=year)
    assert len(priya.rows) == MAX_ROWS and priya.truncated is False
    assert (await read(db_session, tw, tw.admin, window=year)).truncated is True


async def test_a_parent_with_a_hidden_child_is_still_derived(db_session: AsyncSession, tw: TimelineWorld) -> None:
    parent = await dated(db_session, tw, "Visible parent", None, None)
    secret = await dated(db_session, tw, "Quiet harbour plan", dec(3), dec(5), parent=parent, private=True)

    priya = await read(db_session, tw, tw.priya)

    (row,) = priya.rows
    # The cascade derives the parent's dates from every child, so it is no leaf to move.
    assert (row.ref, row.derived, row.editable) == (parent.display_key, True, False)
    assert secret.display_key not in dump(priya)


async def test_issue_tracking_off_answers_like_a_missing_project(db_session: AsyncSession, tw: TimelineWorld) -> None:
    await dated(db_session, tw, "Current work", dec(4), dec(6))
    await db_session.execute(
        delete(EnabledModule).where(EnabledModule.project_id == tw.home.id, EnabledModule.name == "issue_tracking")
    )
    await db_session.commit()
    with pytest.raises(NotFoundError) as caught:
        await read(db_session, tw, tw.alex)
    assert caught.value.message == f"Project '{tw.home.key}' not found"


async def test_a_non_member_gets_the_missing_project_answer(db_session: AsyncSession, tw: TimelineWorld) -> None:
    with pytest.raises(NotFoundError) as hidden:
        await read(db_session, tw, tw.omar)
    with pytest.raises(NotFoundError) as missing:
        await _timeline.build(db_session, tw.omar, "NOPE", now=NOW)
    assert hidden.value.code == missing.value.code == "not_found"
    assert hidden.value.message == f"Project '{tw.home.key}' not found"
    assert missing.value.message == "Project 'NOPE' not found"


async def test_a_project_limited_key_reaches_only_its_projects(db_session: AsyncSession, tw: TimelineWorld) -> None:
    await dated(db_session, tw, "Current work", dec(4), dec(6))
    with bound_scope(ProjectScope(frozenset({tw.world.hidden.id}))), pytest.raises(NotFoundError):
        await read(db_session, tw, tw.alex)
    with bound_scope(ProjectScope(frozenset({tw.home.id}))):
        assert (await read(db_session, tw, tw.alex)).rows


# ---------------------------------------------------------------------------
# Filters
# ---------------------------------------------------------------------------


async def test_filters_narrow_rows_and_unscheduled(db_session: AsyncSession, tw: TimelineWorld) -> None:
    in_19 = await dated(db_session, tw, "In 1.9", dec(2), dec(4), fixed_version_id=tw.v19.id, assignee=tw.alex)
    in_sprint = await dated(db_session, tw, "In the sprint", dec(3), dec(5), sprint_id=tw.sprint.id)
    for_priya = await dated(db_session, tw, "Priya's task", None, dec(6), assignee=tw.priya)
    done = await dated(db_session, tw, "Done already", dec(1), dec(2), assignee=tw.alex)
    await close(db_session, tw, done)
    loose_19 = await dated(db_session, tw, "Undated 1.9", None, None, fixed_version_id=tw.v19.id)

    async def keys(**filters: str) -> tuple[set[str], set[str]]:
        timeline = await read(db_session, tw, tw.alex, **filters)
        return set(refs(timeline.rows)), set(refs(timeline.unscheduled))

    assert await keys(version=str(tw.v19.id)) == ({in_19.display_key}, {loose_19.display_key})
    assert await keys(version="none") == ({in_sprint.display_key, for_priya.display_key, done.display_key}, set())
    assert await keys(sprint=str(tw.sprint.id)) == ({in_sprint.display_key}, set())
    assert await keys(assignee="me") == ({in_19.display_key, done.display_key}, set())
    assert await keys(assignee=tw.priya.login) == ({for_priya.display_key}, set())
    assert (await keys(assignee="none"))[0] == {in_sprint.display_key}
    assert await keys(status="closed") == ({done.display_key}, set())
    assert done.display_key not in (await keys(status="open"))[0]
    assert await keys(status=f"{tw.home.key[:-1]} Closed") == ({done.display_key}, set())


async def test_hidden_and_unknown_assignee_filters_answer_alike(db_session: AsyncSession, tw: TimelineWorld) -> None:
    errors = []
    for login in (tw.omar.login, "nobody_here"):
        with pytest.raises(NotFoundError) as caught:
            await read(db_session, tw, tw.priya, assignee=login)
        errors.append((caught.value.code, caught.value.message.replace(login, "<login>")))
    assert errors[0] == errors[1]


async def test_an_unreadable_version_filter_answers_like_an_unknown_one(
    db_session: AsyncSession, tw: TimelineWorld
) -> None:
    elsewhere = Version(project_id=tw.world.hidden.id, name="Hidden 3.1", status="open", sharing="system")
    db_session.add(elsewhere)
    await db_session.flush()
    theirs = await dated(db_session, tw, "In a hidden version", dec(3), dec(4))
    await db_session.execute(update(Issue).where(Issue.id == theirs.id).values(fixed_version_id=elsewhere.id))
    await db_session.commit()
    missing = 2_147_483_000

    errors = []
    for version_id in (elsewhere.id, missing):
        with pytest.raises(NotFoundError) as caught:
            await read(db_session, tw, tw.priya, version=str(version_id))
        assert str(version_id) in caught.value.message
        errors.append((caught.value.code, caught.value.status_code, caught.value.message.replace(str(version_id), "N")))
    assert errors[0] == errors[1]
    assert "Hidden 3.1" not in errors[0][2]

    # Positive control: an administrator may read the other project, so the filter applies.
    admin = await read(db_session, tw, tw.admin, version=str(elsewhere.id))
    assert refs(admin.rows) == [theirs.display_key]
    # A version of the project itself still filters for a member.
    assert refs((await read(db_session, tw, tw.priya, version=str(tw.v19.id))).rows) == []


@pytest.mark.parametrize(
    ("filters", "field"),
    [
        ({"version": "abc"}, "version"),
        ({"sprint": "-1"}, "sprint"),
        ({"status": "no such status"}, "status"),
        ({"version": "9999999999"}, "version"),
        ({"sprint": "\u00b2"}, "sprint"),
        ({"status": "99999999999"}, "status"),
    ],
)
async def test_bad_filters_are_422(db_session: AsyncSession, tw: TimelineWorld, filters: dict, field: str) -> None:
    with pytest.raises(ValidationError) as caught:
        await read(db_session, tw, tw.alex, **filters)
    assert caught.value.field == field


async def test_bad_group_is_422(db_session: AsyncSession, tw: TimelineWorld) -> None:
    with pytest.raises(ValidationError) as caught:
        await read(db_session, tw, tw.alex, group="tracker")
    assert caught.value.field == "group"


# ---------------------------------------------------------------------------
# Window
# ---------------------------------------------------------------------------


async def test_the_default_window_spans_the_open_rows_padded_by_a_week(
    db_session: AsyncSession, tw: TimelineWorld
) -> None:
    first = await dated(db_session, tw, "Starts early", dec(3), dec(5))
    last = await dated(db_session, tw, "Due late", None, date(2027, 1, 10))
    long_done = await dated(db_session, tw, "Long done", date(2026, 6, 1), date(2026, 6, 3))
    await close(db_session, tw, long_done)

    timeline = await read(db_session, tw, tw.alex, window=(None, None))

    assert (timeline.first_day, timeline.last_day) == (date(2026, 11, 26), date(2027, 1, 17))
    assert set(refs(timeline.rows)) == {first.display_key, last.display_key}


async def test_the_default_window_falls_back_to_closed_rows_then_today(
    db_session: AsyncSession, tw: TimelineWorld
) -> None:
    empty = await read(db_session, tw, tw.alex, window=(None, None))
    # Nothing dated: today (3 Dec in Bangkok) padded by a week.
    assert (empty.first_day, empty.last_day) == (date(2026, 11, 26), dec(10))
    done = await dated(db_session, tw, "Long done", date(2026, 6, 1), date(2026, 6, 3))
    await close(db_session, tw, done)
    only_closed = await read(db_session, tw, tw.alex, window=(None, None))
    assert (only_closed.first_day, only_closed.last_day) == (date(2026, 5, 25), date(2026, 6, 10))
    assert refs(only_closed.rows) == [done.display_key]


async def test_one_bound_keeps_the_other_from_the_rows(db_session: AsyncSession, tw: TimelineWorld) -> None:
    await dated(db_session, tw, "Before", date(2026, 11, 1), date(2026, 11, 5))
    after = await dated(db_session, tw, "After", dec(3), dec(12))

    timeline = await read(db_session, tw, tw.alex, window=("2026-12-01", None))

    assert (timeline.first_day, timeline.last_day) == (dec(1), dec(19))
    assert refs(timeline.rows) == [after.display_key]


@pytest.mark.parametrize(
    ("window", "default"),
    [((None, None), True), (("2026-12-01", None), True), ((None, "2026-12-31"), True), (DECEMBER, False)],
)
async def test_the_window_says_whether_an_end_was_defaulted(
    db_session: AsyncSession, tw: TimelineWorld, window: tuple[str | None, str | None], default: bool
) -> None:
    await dated(db_session, tw, "Plan the launch", dec(3), dec(5))

    timeline = await read(db_session, tw, tw.alex, window=window)

    assert timeline.default_window is default
    assert timeline.as_dict()["window"]["default"] is default


async def test_a_window_selects_rows_whose_dates_touch_it(db_session: AsyncSession, tw: TimelineWorld) -> None:
    spans = await dated(db_session, tw, "Spans the window", date(2026, 11, 20), date(2027, 1, 5))
    starts_in = await dated(db_session, tw, "Starts inside", dec(10), None)
    due_before = await dated(db_session, tw, "Due before", None, date(2026, 11, 30))

    timeline = await read(db_session, tw, tw.alex, window=("2026-12-05", "2026-12-15"))

    assert set(refs(timeline.rows)) == {spans.display_key, starts_in.display_key}
    assert due_before.display_key not in dump(timeline)


async def test_an_open_start_only_issue_runs_until_today(db_session: AsyncSession, tw: TimelineWorld) -> None:
    running = await dated(db_session, tw, "Started last month", date(2026, 11, 1), None)
    stopped = await dated(db_session, tw, "Closed last month", date(2026, 11, 1), None)
    await close(db_session, tw, stopped)

    timeline = await read(db_session, tw, tw.alex)  # from 1 Dec

    assert refs(timeline.rows) == [running.display_key]
    assert timeline.rows[0].shape == "open"


async def test_a_date_before_1900_keeps_the_default_window_valid(db_session: AsyncSession, tw: TimelineWorld) -> None:
    typo = await dated(db_session, tw, "Typo in the year", None, dec(5))
    await db_session.execute(update(Issue).where(Issue.id == typo.id).values(due_date=date(206, 12, 5)))
    await db_session.commit()

    # Alex reads in Bangkok, east of UTC: the first day's UTC instant falls in 1899 without the clamp.
    timeline = await read(db_session, tw, tw.alex, window=(None, None))

    assert timeline.first_day == date(1900, 1, 1)
    assert refs(timeline.rows) == []


async def test_as_of_is_refused(db_session: AsyncSession, tw: TimelineWorld) -> None:
    with pytest.raises(ValidationError) as caught:
        await _timeline.build(db_session, tw.alex, tw.home.key, TimelineFilters(window=TimeWindow(as_of=NOW)), now=NOW)
    assert caught.value.field == "as_of"


async def test_markers_are_the_project_versions_and_sprints_in_the_window(
    db_session: AsyncSession, tw: TimelineWorld
) -> None:
    await dated(db_session, tw, "Open in 1.9", dec(1), dec(2), fixed_version_id=tw.v19.id)

    timeline = await read(db_session, tw, tw.alex, window=("2026-12-01", "2026-12-10"))

    assert [(m.kind, m.name, m.on, m.start, m.end) for m in timeline.markers] == [
        ("sprint", "Sprint 7", None, dec(1), dec(14)),
        ("version", "1.9", dec(8), None, None),
    ]
    later = await read(db_session, tw, tw.alex, window=("2026-12-15", "2026-12-31"))
    assert [(m.kind, m.name) for m in later.markers] == [("version", "2.0")]


# ---------------------------------------------------------------------------
# Limits and query count
# ---------------------------------------------------------------------------


async def test_501_matching_issues_return_500_rows(db_session: AsyncSession, tw: TimelineWorld) -> None:
    like = await dated(db_session, tw, "Template", dec(1), dec(2))
    await bulk_issues(db_session, tw, like, MAX_ROWS)  # with the template: 501

    timeline = await read(db_session, tw, tw.alex, group="none", window=("2026-01-01", "2026-12-31"))

    assert len(timeline.rows) == MAX_ROWS
    assert timeline.truncated is True
    # The cut keeps the rows nearest today (3 Dec): the one left out is among the oldest.
    titles = {r.title for r in timeline.rows}
    missing = ({f"Bulk {n}" for n in range(MAX_ROWS)} | {like.subject}) - titles
    # Bulk 0 and Bulk 480 both end on 5 Jan, the oldest: one of them is left out.
    assert len(missing) == 1 and missing <= {"Bulk 0", "Bulk 480"}, missing
    # The kept rows are still laid out in date order (one group).
    firsts = [r.start or r.due for r in timeline.rows]
    assert firsts == sorted(firsts)  # type: ignore[type-var]


async def test_the_cap_keeps_current_work_over_old_work(db_session: AsyncSession, tw: TimelineWorld) -> None:
    like = await dated(db_session, tw, "Template", date(2026, 1, 1), date(2026, 1, 2))
    await bulk_issues(db_session, tw, like, MAX_ROWS)  # all of 2026, most of it before today
    current = await dated(db_session, tw, "This week", dec(2), dec(9))
    upcoming = await dated(db_session, tw, "Next month", date(2027, 1, 4), date(2027, 1, 8))

    timeline = await read(db_session, tw, tw.alex, window=(None, None))

    assert timeline.truncated is True
    kept = set(refs(timeline.rows))
    assert {current.display_key, upcoming.display_key} <= kept
    assert like.display_key not in kept


async def test_query_count_does_not_grow_with_rows(db_session: AsyncSession, tw: TimelineWorld) -> None:
    like = await dated(db_session, tw, "Template", dec(1), dec(2))
    small_ids = await bulk_issues(db_session, tw, like, 5, start=100)
    await db_session.execute(
        insert(IssueRelation),
        [
            {"issue_from_id": small_ids[0], "issue_to_id": i, "relation_type": "precedes", "delay": 0}
            for i in small_ids[1:]
        ],
    )
    # One parent in the small set too, so both reads take every step.
    await db_session.execute(update(Issue).where(Issue.id == small_ids[2]).values(parent_id=small_ids[1]))
    await db_session.commit()
    year = ("2026-01-01", "2026-12-31")
    small: dict[str, int] = {}
    for group in GROUPS:
        await read(db_session, tw, tw.alex, group=group, window=year)  # warm-up
        with recorded_statements(db_session) as statements:
            await read(db_session, tw, tw.alex, group=group, window=year)
        small[group] = len(statements)

    ids = await bulk_issues(db_session, tw, like, MAX_ROWS - 6, start=1000)
    relations = [
        {"issue_from_id": ids[n], "issue_to_id": ids[n + 1], "relation_type": "precedes", "delay": n % 3}
        for n in range(300)
    ]
    await db_session.execute(insert(IssueRelation), relations)
    # Parents: every tenth bulk issue becomes a child of the one before it.
    for n in range(10, 200, 10):
        await db_session.execute(update(Issue).where(Issue.id == ids[n]).values(parent_id=ids[n - 1]))
    await db_session.commit()

    for group in GROUPS:
        with recorded_statements(db_session) as large:
            timeline = await read(db_session, tw, tw.alex, group=group, window=year)
        assert len(timeline.rows) == MAX_ROWS
        assert len(timeline.dependencies) == 300 + 4
        assert any(row.derived for row in timeline.rows)
        # 500 rows and 300 relations cost the same statements as six rows.
        assert len(large) == small[group], (group, small[group], len(large))
        assert len(large) <= 45, large


async def test_scope_and_visibility_are_resolved_once_per_read(
    db_session: AsyncSession, tw: TimelineWorld, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Every step that reads the visibility runs: a parent, a broken precedes link, a late version with open
    # issues (its marker reads them), a sprint marker.
    late = Version(project_id=tw.home.id, name="1.8", status="open", effective_date=dec(1))
    db_session.add(late)
    await db_session.flush()
    first = await dated(db_session, tw, "Design", dec(2), dec(6), fixed_version_id=late.id)
    second = await dated(db_session, tw, "Build", dec(4), dec(8), fixed_version_id=tw.v19.id)
    await dated(db_session, tw, "Build part", dec(4), dec(5), parent=second)
    await precedes(db_session, first, second)

    counts = {"visibility": 0, "scope": 0}
    clause = issue_service.IssueService.visible_issues_clause
    real_scopes = {mod: mod.resolve_scope for mod in (timeline_service, calendar_service)}

    async def counted_clause(self, session, user, *args, **kwargs):
        counts["visibility"] += 1
        return await clause(self, session, user, *args, **kwargs)

    def counted_scope(real):
        async def resolve(*args, **kwargs):
            counts["scope"] += 1
            return await real(*args, **kwargs)

        return resolve

    monkeypatch.setattr(issue_service.IssueService, "visible_issues_clause", counted_clause)
    for module, real in real_scopes.items():
        monkeypatch.setattr(module, "resolve_scope", counted_scope(real))

    timeline = await read(db_session, tw, tw.alex)

    assert counts == {"visibility": 1, "scope": 1}
    # The steps ran: the version and sprint markers, the dependency and the late version's marker.
    assert {m.name for m in timeline.markers} >= {"1.8", "Sprint 7"}
    (late_marker,) = [m for m in timeline.markers if m.name == "1.8"]
    assert [m.code for m in late_marker.markers] == [VERSION_OVERDUE]
    assert STARTS_BEFORE_PREDECESSOR_ENDS in [m.code for m in row_of(timeline, second).markers]
    assert len(timeline.dependencies) == 1


async def test_a_scope_resolved_for_one_reader_lends_no_visibility_to_another(
    db_session: AsyncSession, tw: TimelineWorld
) -> None:
    secret = await dated(db_session, tw, "Quiet harbour plan", dec(3), dec(8), assignee=tw.alex, private=True)
    scope = await resolve_scope(db_session, tw.alex, CalendarScope(SCOPE_PROJECT, tw.home.key))
    alex_clause = await readable_issues_clause(db_session, tw.alex)
    carried = scope.with_readable(tw.alex, alex_clause)
    assert carried.readable_for(tw.alex) is alex_clause
    assert carried.readable_for(tw.priya) is None
    assert scope.readable_for(tw.alex) is None

    window = calendar_service.calendar_window(TimeWindow(), tw.priya.timezone, NOW)
    query = CalendarQuery(db_session, tw.priya, carried, window, frozenset())
    priya_clause = await query_readable(query)
    assert priya_clause is not alex_clause
    seen = set((await db_session.execute(select(Issue.id).where(Issue.id == secret.id, priya_clause))).scalars())
    assert seen == set()
    alex_query = CalendarQuery(db_session, tw.alex, carried, window, frozenset())
    assert await query_readable(alex_query) is alex_clause


@pytest.mark.parametrize("window", [(None, None), DECEMBER])
async def test_open_and_closed_filters_hold_in_every_window(
    db_session: AsyncSession, tw: TimelineWorld, window: tuple[str | None, str | None]
) -> None:
    """The default window reads each date index on its own: the status filter must still apply there."""
    still_open = await dated(db_session, tw, "Still open", dec(3), dec(5))
    done = await dated(db_session, tw, "Done already", dec(2), dec(4))
    await close(db_session, tw, done)

    open_rows = await read(db_session, tw, tw.alex, window=window, status="open")
    closed_rows = await read(db_session, tw, tw.alex, window=window, status="closed")

    assert refs(open_rows.rows) == [still_open.display_key]
    assert refs(closed_rows.rows) == [done.display_key]
