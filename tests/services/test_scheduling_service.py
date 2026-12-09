"""The scheduling cascade against the database: plan, apply, refusals, history and notifications.

Every case re-reads the stored issues and asserts start **and** due. The
permission cases run with non-admin members (an administrator passes every
check), and the agent cases with a service account working for a person, where
the on-behalf-of guard can actually refuse.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.i18n import recipient_locale
from specivo.models.auth import ApiKey
from specivo.models.issue import Issue
from specivo.models.journal import Journal, JournalDetail
from specivo.models.notification import Notification
from specivo.models.relation import IssueRelation
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.models.workflow import WorkflowFieldRule
from specivo.schemas.issue import IssueCreate, IssueUpdate
from specivo.services import acting_principal
from specivo.services.agent_session_service import AgentSessionService
from specivo.services.api_key_service import ApiKeyService
from specivo.services.issue_service import IssueService
from specivo.services.notification_render import render_notifications
from specivo.services.relation_service import RelationService
from specivo.services.scheduling_planner import Change, Mode
from specivo.services.scheduling_service import (
    CascadeBlockedError,
    PlanChangedError,
    SchedulingError,
    SchedulingService,
)
from specivo.services.watcher_service import WatcherService
from specivo.testing.conftest_base import only_own_audit_rows
from tests.factories.user import ServiceAccountFactory, UserFactory
from tests.integration.link_graph_helpers import World, build_world, grant

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.service]

_EDITING = ["view_issues", "edit_issues", "manage_issue_relations"]
_scheduling = SchedulingService()
_issues = IssueService()


def dec(day: int) -> date:
    return date(2026, 12, day)


@dataclass
class Cast:
    world: World
    alex: User  # edits issues in both projects
    priya: User  # views ``home`` only, watches issues
    bot: User  # a service account working for Alex
    loner: User  # a service account working for nobody


@pytest.fixture
async def cast(db_session: AsyncSession) -> Cast:
    return await build_cast(db_session, "SCH")


async def build_cast(db_session: AsyncSession, prefix: str) -> Cast:
    """The world and people of these tests; *prefix* keeps keys and logins unique per module."""
    world = await build_world(db_session, prefix)
    login = prefix.lower()
    alex = UserFactory.build(login=f"{login}_alex", status="active", timezone="Asia/Bangkok")
    priya = UserFactory.build(login=f"{login}_priya", status="active")
    db_session.add_all([alex, priya])
    await db_session.flush()
    bot = ServiceAccountFactory.build(login=f"{login}_bot", status="active", works_for_id=alex.id)
    loner = ServiceAccountFactory.build(login=f"{login}_loner", status="active")
    db_session.add_all([bot, loner])
    await db_session.commit()
    for user in (alex, bot, loner):
        await grant(db_session, user, world.home, _EDITING)
    await grant(db_session, priya, world.home, ["view_issues"])
    return Cast(world, alex, priya, bot, loner)


async def dated(
    db: AsyncSession,
    cast: Cast,
    subject: str,
    start: date | None,
    due: date | None,
    *,
    project=None,
    parent: Issue | None = None,
    private: bool = False,
) -> Issue:
    """An issue with *start* and *due*, created by the admin."""
    project = project or cast.world.home
    created = await _issues.create(
        db,
        project,
        IssueCreate(
            project_key=project.key,
            tracker_id=cast.world.tracker_id,
            subject=subject,
            start_date=start,
            due_date=due,
            parent_id=parent.id if parent is not None else None,
            is_private=private,
        ),
        cast.world.admin,
    )
    await db.commit()
    await db.refresh(created)
    return created


async def precedes(db: AsyncSession, pred: Issue, succ: Issue, delay: int | None = 0) -> None:
    """A stored relation, without the creation path's own cascade."""
    db.add(IssueRelation(issue_from_id=pred.id, issue_to_id=succ.id, relation_type="precedes", delay=delay))
    await db.commit()


async def reread(db: AsyncSession, *issues: Issue) -> list[tuple[date | None, date | None]]:
    out = []
    for item in issues:
        await db.refresh(item)
        out.append((item.start_date, item.due_date))
    return out


async def journals_of(db: AsyncSession, item: Issue) -> list[Journal]:
    rows = await db.execute(select(Journal).where(Journal.issue_id == item.id).order_by(Journal.id))
    return list(rows.scalars())


async def date_details(db: AsyncSession, journal: Journal) -> dict[str, tuple[str | None, str | None]]:
    rows = await db.execute(select(JournalDetail).where(JournalDetail.journal_id == journal.id))
    return {d.prop_key: (d.old_value, d.new_value) for d in rows.scalars() if d.prop_key in ("start_date", "due_date")}


async def schedule_reason(db: AsyncSession, journal: Journal) -> tuple[str, str | None, str | None] | None:
    """The ``schedule`` detail of a history entry: (reason, delay, key of the issue it followed), or None."""
    rows = await db.execute(
        select(JournalDetail).where(JournalDetail.journal_id == journal.id, JournalDetail.property == "schedule")
    )
    found = [(d.prop_key, d.old_value, d.new_value) for d in rows.scalars()]
    assert len(found) <= 1
    return found[0] if found else None


async def _key(db: AsyncSession, user: User) -> tuple[ApiKey, int]:
    key, _raw = await ApiKeyService().create_key(db, user_id=user.id, name=f"{user.login}-key")
    agent_session = await AgentSessionService().get_or_create_session(db, key.id, user.id)
    await db.commit()
    return key, agent_session.id


@contextmanager
def through(user: User, key: ApiKey, agent_session_id: int) -> Iterator[None]:
    """Run a block as the authenticated API key call of *user* would."""
    with acting_principal.bound(acting_principal.resolve(user, key, agent_session_id)):
        yield


async def alex_start_date_readonly(db: AsyncSession, cast: Cast, status_id: int) -> None:
    """A workflow rule making the start date read-only in *status_id* for Alex's role (the agents' roles have none)."""
    role_id = (
        await db.execute(select(Role.id).where(Role.name == f"role-{cast.world.home.key}-{cast.alex.login}"))
    ).scalar_one()
    db.add(
        WorkflowFieldRule(
            tracker_id=cast.world.tracker_id,
            role_id=role_id,
            status_id=status_id,
            field_name="start_date",
            rule="readonly",
        )
    )
    await db.commit()


async def chain(db: AsyncSession, cast: Cast) -> tuple[Issue, Issue, Issue]:
    a = await dated(db, cast, "Lay the foundation", dec(1), dec(5))
    b = await dated(db, cast, "Raise the walls", dec(6), dec(10))
    c = await dated(db, cast, "Fit the roof", dec(11), dec(12))
    await precedes(db, a, b, 0)
    await precedes(db, b, c, 2)
    return a, b, c


# ---------------------------------------------------------------------------
# Plan and apply
# ---------------------------------------------------------------------------


class TestPlanAndApply:
    async def test_preview_writes_nothing(self, db_session, cast):
        a, b, c = await chain(db_session, cast)
        plan = await _scheduling.plan(db_session, cast.alex, [Change(a.id, due=dec(8))])
        assert [(m.issue_ref, m.new_start, m.new_due) for m in plan.moves] == [
            (a.display_key, dec(1), dec(8)),
            (b.display_key, dec(9), dec(13)),
            (c.display_key, dec(16), dec(17)),
        ]
        assert plan.applicable and plan.conflicts_remaining == ()
        await db_session.commit()
        assert await reread(db_session, a, b, c) == [(dec(1), dec(5)), (dec(6), dec(10)), (dec(11), dec(12))]
        assert [await journals_of(db_session, i) for i in (a, b, c)] == [[], [], []]

    async def test_apply_writes_exactly_the_plan_with_history(self, db_session, cast):
        a, b, c = await chain(db_session, cast)
        plan = await _scheduling.plan(db_session, cast.alex, [Change(a.id, due=dec(8))])
        applied = await _scheduling.apply(db_session, cast.alex, [Change(a.id, due=dec(8))], Mode.PUSH, plan.plan_token)
        await db_session.commit()
        assert applied.moves == plan.moves
        assert await reread(db_session, a, b, c) == [(dec(1), dec(8)), (dec(9), dec(13)), (dec(16), dec(17))]

        (jb,) = await journals_of(db_session, b)
        (jc,) = await journals_of(db_session, c)
        (ja,) = await journals_of(db_session, a)
        # Why a follower moved is a detail naming the predecessor, never note text (shown per reader).
        assert (jb.user_id, jb.notes, jc.notes) == (cast.alex.id, None, None)
        assert await schedule_reason(db_session, jb) == ("follows", None, a.display_key)
        assert await schedule_reason(db_session, jc) == ("follows", "2", b.display_key)
        assert ja.notes is None  # no count of followers some readers may not see
        assert await schedule_reason(db_session, ja) is None
        assert await date_details(db_session, jb) == {
            "start_date": ("2026-12-06", "2026-12-09"),
            "due_date": ("2026-12-10", "2026-12-13"),
        }
        # A person in the browser: no key, nobody acted for.
        assert (jb.api_key_id, jb.on_behalf_of_id) == (None, None)
        audit = (
            (
                await db_session.execute(
                    only_own_audit_rows(select(SecurityAuditLog)).where(
                        SecurityAuditLog.event_type == "schedule_applied"
                    )
                )
            )
            .scalars()
            .all()
        )
        assert [(e.user_id, e.details["moved"]) for e in audit] == [(cast.alex.id, 3)]

    async def test_a_watcher_of_every_issue_gets_one_summary_notification(self, db_session, cast):
        a, b, c = await chain(db_session, cast)
        for item in (a, b, c):
            await WatcherService().auto_watch(db_session, item, cast.priya)
        await db_session.commit()
        plan = await _scheduling.plan(db_session, cast.alex, [Change(a.id, due=dec(8))])
        await _scheduling.apply(db_session, cast.alex, [Change(a.id, due=dec(8))], "push", plan.plan_token)
        await db_session.commit()
        rows = (await db_session.execute(select(Notification).where(Notification.user_id == cast.priya.id))).scalars()
        rows = list(rows)
        assert len(rows) == 1
        assert rows[0].issue_id == a.id
        assert rows[0].data["events"][-1]["cascade_issues"] == 3
        (view,) = await render_notifications(db_session, cast.priya, rows)
        assert view.title.endswith("rescheduled this and 2 other issues")

    async def test_the_summary_notification_is_translated_for_a_thai_reader(self, db_session, cast):
        a, b, c = await chain(db_session, cast)
        for item in (a, b, c):
            await WatcherService().auto_watch(db_session, item, cast.priya)
        await db_session.commit()
        plan = await _scheduling.plan(db_session, cast.alex, [Change(a.id, due=dec(8))])
        await _scheduling.apply(db_session, cast.alex, [Change(a.id, due=dec(8))], "push", plan.plan_token)
        await db_session.commit()
        rows = list(
            (await db_session.execute(select(Notification).where(Notification.user_id == cast.priya.id))).scalars()
        )
        with recipient_locale("th"):
            (view,) = await render_notifications(db_session, cast.priya, rows)
        assert "rescheduled" not in view.title
        assert "เลื่อนกำหนดการของงานนี้และงานอื่นอีก 2 งาน" in view.title

    async def test_applying_the_current_dates_is_a_no_op(self, db_session, cast):
        a, b, c = await chain(db_session, cast)
        changes = [Change(a.id, start=dec(1), due=dec(5))]
        plan = await _scheduling.plan(db_session, cast.alex, changes)
        assert plan.moves == ()
        await _scheduling.apply(db_session, cast.alex, changes, Mode.PUSH, plan.plan_token)
        await db_session.commit()
        assert [await journals_of(db_session, i) for i in (a, b, c)] == [[], [], []]

    async def test_shift_moves_followers_earlier(self, db_session, cast):
        a, b, c = await chain(db_session, cast)
        changes = [Change(a.id, due=dec(3))]
        plan = await _scheduling.plan(db_session, cast.alex, changes, Mode.SHIFT)
        await _scheduling.apply(db_session, cast.alex, changes, Mode.SHIFT, plan.plan_token)
        await db_session.commit()
        assert await reread(db_session, a, b, c) == [(dec(1), dec(3)), (dec(4), dec(8)), (dec(9), dec(10))]

    async def test_a_stale_plan_is_refused_and_a_fresh_one_applies(self, db_session, cast):
        a, b, c = await chain(db_session, cast)
        changes = [Change(a.id, due=dec(8))]
        stale = await _scheduling.plan(db_session, cast.alex, changes)
        # Somebody edits B between the preview and the apply.
        await _issues.update_with_journal(
            db_session, b, IssueUpdate(due_date=dec(11), lock_version=b.lock_version), cast.world.admin
        )
        await db_session.commit()
        with pytest.raises(PlanChangedError) as caught:
            await _scheduling.apply(db_session, cast.alex, changes, Mode.PUSH, stale.plan_token)
        assert caught.value.status_code == 409 and caught.value.code == "plan_changed"
        assert await reread(db_session, a, b, c) == [(dec(1), dec(5)), (dec(6), dec(11)), (dec(11), dec(12))]

        fresh = await _scheduling.plan(db_session, cast.alex, changes)
        await _scheduling.apply(db_session, cast.alex, changes, Mode.PUSH, fresh.plan_token)
        await db_session.commit()
        assert await reread(db_session, a, b, c) == [(dec(1), dec(8)), (dec(9), dec(14)), (dec(17), dec(18))]

    async def test_dates_are_calendar_dates_for_bangkok_and_utc_users(self, db_session, cast):
        """Alex works in Asia/Bangkok, the admin in UTC: both plans give the same calendar dates."""
        a, b, c = await chain(db_session, cast)
        assert cast.alex.timezone == "Asia/Bangkok" and cast.world.admin.timezone == "UTC"
        changes = [Change(a.id, due=dec(31))]
        bangkok = await _scheduling.plan(db_session, cast.alex, changes)
        utc = await _scheduling.plan(db_session, cast.world.admin, changes)
        assert [(m.new_start, m.new_due) for m in bangkok.moves] == [(m.new_start, m.new_due) for m in utc.moves]
        await _scheduling.apply(db_session, cast.alex, changes, Mode.PUSH, bangkok.plan_token)
        await db_session.commit()
        assert await reread(db_session, b, c) == [
            (date(2027, 1, 1), date(2027, 1, 5)),
            (date(2027, 1, 8), date(2027, 1, 9)),
        ]


# ---------------------------------------------------------------------------
# Rule 3 on stored issues, parents, cycles, projects
# ---------------------------------------------------------------------------


class TestShapes:
    async def test_successors_with_one_date_or_none(self, db_session, cast):
        a = await dated(db_session, cast, "Draft the spec", dec(1), dec(5))
        due_only = await dated(db_session, cast, "Review the spec", None, dec(6))
        start_only = await dated(db_session, cast, "Order parts", dec(6), None)
        undated = await dated(db_session, cast, "Ship it", None, None)
        for succ in (due_only, start_only, undated):
            await precedes(db_session, a, succ)
        changes = [Change(a.id, due=dec(9))]
        plan = await _scheduling.plan(db_session, cast.alex, changes)
        await _scheduling.apply(db_session, cast.alex, changes, Mode.PUSH, plan.plan_token)
        await db_session.commit()
        assert await reread(db_session, due_only, start_only, undated) == [
            (None, dec(10)),
            (dec(10), None),
            (dec(10), None),
        ]

    async def test_a_child_growing_its_parent_pushes_the_parent_s_successor(self, db_session, cast):
        parent = await dated(db_session, cast, "Release", None, None)
        first = await dated(db_session, cast, "Build", dec(1), dec(4), parent=parent)
        second = await dated(db_session, cast, "Test", dec(3), dec(6), parent=parent)
        after = await dated(db_session, cast, "Announce", dec(7), dec(8))
        await precedes(db_session, parent, after)
        assert await reread(db_session, parent) == [(dec(1), dec(6))]
        changes = [Change(second.id, start=dec(5), due=dec(8))]
        plan = await _scheduling.plan(db_session, cast.alex, changes)
        assert [(m.issue_ref, m.new_start, m.new_due) for m in plan.derived] == [(parent.display_key, dec(1), dec(8))]
        await _scheduling.apply(db_session, cast.alex, changes, Mode.PUSH, plan.plan_token)
        await db_session.commit()
        assert await reread(db_session, parent, first, second, after) == [
            (dec(1), dec(8)),
            (dec(1), dec(4)),
            (dec(5), dec(8)),
            (dec(9), dec(10)),
        ]
        (journal,) = await journals_of(db_session, after)
        assert await schedule_reason(db_session, journal) == ("follows", None, parent.display_key)

    async def test_the_mixed_cycle_is_reported_and_nothing_changes(self, db_session, cast):
        a = await dated(db_session, cast, "Plan", dec(1), dec(5))
        b = await dated(db_session, cast, "Phase", None, None)
        child = await dated(db_session, cast, "Phase step", dec(6), dec(9), parent=b)
        await precedes(db_session, a, b)
        await precedes(db_session, child, a)
        with pytest.raises(SchedulingError) as caught:
            await _scheduling.plan(db_session, cast.alex, [Change(a.id, due=dec(8))])
        assert caught.value.code == "scheduling_cycle" and caught.value.status_code == 422
        assert sorted(caught.value.details["issues"]) == sorted([a.display_key, b.display_key, child.display_key])
        with pytest.raises(PlanChangedError):  # the token is checked before any planning
            await _scheduling.apply(db_session, cast.alex, [Change(a.id, due=dec(8))], Mode.PUSH, "x")
        await db_session.rollback()
        assert await reread(db_session, a, child) == [(dec(1), dec(5)), (dec(6), dec(9))]

    async def test_a_cycle_through_a_hidden_issue_refuses_the_apply_as_a_hidden_move(self, db_session, cast):
        """The preview plans the visible issues: the child, behind its hidden parent, may move."""
        a = await dated(db_session, cast, "Plan", dec(1), dec(5))
        b = await dated(db_session, cast, "Quiet harbour plan", None, None, private=True)
        child = await dated(db_session, cast, "Phase step", dec(6), dec(9), parent=b)
        await precedes(db_session, a, b)
        await precedes(db_session, child, a)
        changes = [Change(a.id, due=dec(8))]
        plan = await _scheduling.plan(db_session, cast.alex, changes)
        assert [m.issue_ref for m in plan.may_move] == [child.display_key] and plan.hidden_affected
        with pytest.raises(CascadeBlockedError) as caught:
            await _scheduling.apply(db_session, cast.alex, changes, Mode.PUSH, plan.plan_token)
        # The same answer as a hidden move: a cycle error would tell more (and was free to ask for).
        assert caught.value.details == {"blocked": [], "hidden_blocked": True}

    async def test_a_graph_over_the_load_cap_is_cascade_too_large(self, db_session, cast, monkeypatch):
        from specivo.services import scheduling_service

        a, b, c = await chain(db_session, cast)
        monkeypatch.setattr(scheduling_service, "MAX_LOADED", 2)
        with pytest.raises(SchedulingError) as caught:
            await _scheduling.plan(db_session, cast.alex, [Change(a.id, due=dec(8))])
        assert (caught.value.code, caught.value.status_code) == ("cascade_too_large", 422)

    async def test_a_relation_across_projects_moves_both_when_both_are_editable(self, db_session, cast):
        await grant(db_session, cast.alex, cast.world.hidden, _EDITING)
        a = await dated(db_session, cast, "Design", dec(1), dec(5))
        other = await dated(db_session, cast, "Manufacture", dec(6), dec(9), project=cast.world.hidden)
        await precedes(db_session, a, other)
        changes = [Change(a.id, due=dec(7))]
        plan = await _scheduling.plan(db_session, cast.alex, changes)
        await _scheduling.apply(db_session, cast.alex, changes, Mode.PUSH, plan.plan_token)
        await db_session.commit()
        assert await reread(db_session, other) == [(dec(8), dec(11))]


# ---------------------------------------------------------------------------
# Refusals: all or nothing, without leaking titles
# ---------------------------------------------------------------------------


class TestRefusals:
    async def test_a_visible_issue_the_actor_may_not_edit_blocks_the_whole_cascade(self, db_session, cast):
        await grant(db_session, cast.alex, cast.world.hidden, ["view_issues"])
        a = await dated(db_session, cast, "Design", dec(1), dec(5))
        other = await dated(db_session, cast, "Manufacture", dec(6), dec(9), project=cast.world.hidden)
        await precedes(db_session, a, other)
        changes = [Change(a.id, due=dec(7))]
        plan = await _scheduling.plan(db_session, cast.alex, changes)
        assert [(m.issue_ref, m.reason) for m in plan.blocked] == [(other.display_key, "not_permitted")]
        assert [m.issue_ref for m in plan.moves] == [a.display_key]
        with pytest.raises(CascadeBlockedError) as caught:
            await _scheduling.apply(db_session, cast.alex, changes, Mode.PUSH, plan.plan_token)
        assert caught.value.status_code == 403
        assert caught.value.details == {
            "blocked": [{"issue": other.display_key, "reason": "not_permitted"}],
            "hidden_blocked": False,
        }
        await db_session.rollback()
        assert await reread(db_session, a, other) == [(dec(1), dec(5)), (dec(6), dec(9))]

    async def test_a_private_successor_is_only_flagged(self, db_session, cast):
        a = await dated(db_session, cast, "Design", dec(1), dec(5))
        secret = await dated(db_session, cast, "Quiet harbour plan", dec(6), dec(9), private=True)
        await precedes(db_session, a, secret)
        changes = [Change(a.id, due=dec(7))]
        plan = await _scheduling.plan(db_session, cast.alex, changes)
        assert (plan.blocked, plan.may_move, plan.hidden_affected, plan.applicable) == ((), (), True, True)
        assert secret.display_key not in repr(plan) and "Quiet harbour" not in repr(plan)
        with pytest.raises(CascadeBlockedError) as caught:
            await _scheduling.apply(db_session, cast.alex, changes, Mode.PUSH, plan.plan_token)
        assert caught.value.details == {"blocked": [], "hidden_blocked": True}
        assert "Quiet harbour" not in str(caught.value.details) + caught.value.message
        await db_session.rollback()
        assert await reread(db_session, a, secret) == [(dec(1), dec(5)), (dec(6), dec(9))]

    async def test_a_workflow_rule_refusing_the_date_write_blocks(self, db_session, cast):
        a, b, c = await chain(db_session, cast)
        role_id = (
            await db_session.execute(
                select(Role.id).where(Role.name == f"role-{cast.world.home.key}-{cast.alex.login}")
            )
        ).scalar_one()
        db_session.add(
            WorkflowFieldRule(
                tracker_id=cast.world.tracker_id,
                role_id=role_id,
                status_id=c.status_id,
                field_name="start_date",
                rule="readonly",
            )
        )
        await db_session.commit()
        changes = [Change(a.id, due=dec(8))]
        plan = await _scheduling.plan(db_session, cast.alex, changes)
        assert {m.reason for m in plan.blocked} == {"workflow_rule"}
        with pytest.raises(CascadeBlockedError):
            await _scheduling.apply(db_session, cast.alex, changes, Mode.PUSH, plan.plan_token)

    async def test_a_write_failing_midway_leaves_nothing(self, db_session, cast, monkeypatch):
        """The second move fails after the first was written: dates, history and notifications roll back."""
        a, b, c = await chain(db_session, cast)
        for item in (a, b, c):
            await WatcherService().auto_watch(db_session, item, cast.priya)
        await db_session.commit()
        changes = [Change(a.id, due=dec(8))]
        plan = await _scheduling.plan(db_session, cast.alex, changes)
        real = IssueService.update_with_journal
        calls = {"n": 0}

        async def failing(self, session, issue, data, user, notes=None, api_key_id=None):
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("disk full")
            return await real(self, session, issue, data, user, notes, api_key_id)

        monkeypatch.setattr(IssueService, "update_with_journal", failing)
        with pytest.raises(RuntimeError):
            await _scheduling.apply(db_session, cast.alex, changes, Mode.PUSH, plan.plan_token)
        monkeypatch.setattr(IssueService, "update_with_journal", real)
        assert await reread(db_session, a, b, c) == [(dec(1), dec(5)), (dec(6), dec(10)), (dec(11), dec(12))]
        assert [await journals_of(db_session, i) for i in (a, b, c)] == [[], [], []]
        rows = await db_session.execute(select(Notification).where(Notification.user_id == cast.priya.id))
        assert list(rows.scalars()) == []

    async def test_a_requested_issue_the_actor_cannot_see_is_not_found(self, db_session, cast):
        secret = await dated(db_session, cast, "Quiet harbour plan", dec(1), dec(5), private=True)
        from specivo.core.exceptions import NotFoundError

        with pytest.raises(NotFoundError) as caught:
            await _scheduling.plan(db_session, cast.alex, [Change(secret.id, due=dec(7))])
        assert "Quiet harbour" not in caught.value.message


# ---------------------------------------------------------------------------
# On behalf of
# ---------------------------------------------------------------------------


class TestOnBehalfOf:
    async def test_an_agent_for_alex_records_both_in_the_history(self, db_session, cast):
        a, b, c = await chain(db_session, cast)
        key, agent_session_id = await _key(db_session, cast.bot)
        changes = [Change(a.id, due=dec(8))]
        with through(cast.bot, key, agent_session_id):
            plan = await _scheduling.plan(db_session, cast.bot, changes)
            await _scheduling.apply(db_session, cast.bot, changes, Mode.PUSH, plan.plan_token)
        await db_session.commit()
        assert await reread(db_session, b, c) == [(dec(9), dec(13)), (dec(16), dec(17))]
        for item in (a, b, c):
            (journal,) = await journals_of(db_session, item)
            assert (journal.user_id, journal.api_key_id, journal.on_behalf_of_id) == (cast.bot.id, key.id, cast.alex.id)
        (audit,) = (
            (
                await db_session.execute(
                    only_own_audit_rows(select(SecurityAuditLog)).where(
                        SecurityAuditLog.event_type == "schedule_applied"
                    )
                )
            )
            .scalars()
            .all()
        )
        assert audit.details["on_behalf_of"] == cast.alex.id

    async def test_an_issue_only_the_agent_may_edit_blocks_the_cascade(self, db_session, cast):
        """The bot may edit the other project; Alex may only view it there."""
        await grant(db_session, cast.bot, cast.world.hidden, _EDITING)
        await grant(db_session, cast.alex, cast.world.hidden, ["view_issues"])
        a = await dated(db_session, cast, "Design", dec(1), dec(5))
        other = await dated(db_session, cast, "Manufacture", dec(6), dec(9), project=cast.world.hidden)
        await precedes(db_session, a, other)
        key, agent_session_id = await _key(db_session, cast.bot)
        bot_id = cast.bot.id
        changes = [Change(a.id, due=dec(7))]
        with through(cast.bot, key, agent_session_id):
            plan = await _scheduling.plan(db_session, cast.bot, changes)
            assert [(m.issue_ref, m.reason) for m in plan.blocked] == [
                (other.display_key, "on_behalf_of_not_permitted")
            ]
            with pytest.raises(CascadeBlockedError):
                await _scheduling.apply(db_session, cast.bot, changes, Mode.PUSH, plan.plan_token)
        await db_session.rollback()
        assert await reread(db_session, a, other) == [(dec(1), dec(5)), (dec(6), dec(9))]
        refusals = (
            (
                await db_session.execute(
                    select(SecurityAuditLog).where(
                        SecurityAuditLog.event_type == "on_behalf_of_refused", SecurityAuditLog.user_id == bot_id
                    )
                )
            )
            .scalars()
            .all()
        )
        assert [r.details["reason"] for r in refusals] == ["on_behalf_of_not_permitted"]
        assert "Manufacture" not in str(refusals[0].details)

    async def test_a_date_rule_of_the_person_blocks_the_cascade(self, db_session, cast):
        """Start dates are read-only for Alex's role in the status; the bot's own role has no rule."""
        a, b, c = await chain(db_session, cast)
        await alex_start_date_readonly(db_session, cast, c.status_id)
        key, agent_session_id = await _key(db_session, cast.bot)
        bot_id = cast.bot.id
        changes = [Change(a.id, due=dec(8))]
        with through(cast.bot, key, agent_session_id):
            plan = await _scheduling.plan(db_session, cast.bot, changes)
            assert {m.reason for m in plan.blocked} == {"on_behalf_of_not_permitted"}
            assert all(m.message is None for m in plan.blocked)
            with pytest.raises(CascadeBlockedError):
                await _scheduling.apply(db_session, cast.bot, changes, Mode.PUSH, plan.plan_token)
        await db_session.rollback()
        assert await reread(db_session, a, b, c) == [(dec(1), dec(5)), (dec(6), dec(10)), (dec(11), dec(12))]
        refusals = (
            (
                await db_session.execute(
                    select(SecurityAuditLog).where(
                        SecurityAuditLog.event_type == "on_behalf_of_refused", SecurityAuditLog.user_id == bot_id
                    )
                )
            )
            .scalars()
            .all()
        )
        assert [r.details["reason"] for r in refusals] == ["on_behalf_of_not_permitted"]

    async def test_a_date_rule_of_the_person_does_not_bind_an_autonomous_agent(self, db_session, cast):
        """The rule binds Alex only: the autonomous agent's cascade goes through."""
        a, b, c = await chain(db_session, cast)
        await alex_start_date_readonly(db_session, cast, c.status_id)
        key, agent_session_id = await _key(db_session, cast.loner)
        changes = [Change(a.id, due=dec(8))]
        with through(cast.loner, key, agent_session_id):
            plan = await _scheduling.plan(db_session, cast.loner, changes)
            assert plan.blocked == ()
            await _scheduling.apply(db_session, cast.loner, changes, Mode.PUSH, plan.plan_token)
        await db_session.commit()
        assert await reread(db_session, b, c) == [(dec(9), dec(13)), (dec(16), dec(17))]

    async def test_a_private_issue_of_the_agent_that_alex_cannot_see_is_flagged_and_audited(self, db_session, cast):
        a = await dated(db_session, cast, "Design", dec(1), dec(5))
        secret = await dated(db_session, cast, "Quiet harbour plan", dec(6), dec(9), private=True)
        secret.assigned_to_id = cast.bot.id
        await db_session.commit()
        await precedes(db_session, a, secret)
        key, agent_session_id = await _key(db_session, cast.bot)
        bot_id = cast.bot.id
        changes = [Change(a.id, due=dec(7))]
        with through(cast.bot, key, agent_session_id):
            plan = await _scheduling.plan(db_session, cast.bot, changes)
            assert (plan.blocked, plan.hidden_affected) == ((), True)
            assert secret.display_key not in repr(plan)
            with pytest.raises(CascadeBlockedError) as caught:
                await _scheduling.apply(db_session, cast.bot, changes, Mode.PUSH, plan.plan_token)
        assert caught.value.details == {"blocked": [], "hidden_blocked": True}
        await db_session.rollback()
        refusals = (
            (
                await db_session.execute(
                    select(SecurityAuditLog).where(
                        SecurityAuditLog.event_type == "on_behalf_of_refused", SecurityAuditLog.user_id == bot_id
                    )
                )
            )
            .scalars()
            .all()
        )
        # The agent sees the issue and Alex does not: audited, without naming it.
        assert [r.details["reason"] for r in refusals] == ["on_behalf_of_not_permitted"]
        assert "Quiet harbour" not in str(refusals[0].details)

    async def test_an_autonomous_agent_is_recorded_as_autonomous(self, db_session, cast):
        a, b, c = await chain(db_session, cast)
        key, agent_session_id = await _key(db_session, cast.loner)
        changes = [Change(a.id, due=dec(8))]
        with through(cast.loner, key, agent_session_id):
            plan = await _scheduling.plan(db_session, cast.loner, changes)
            await _scheduling.apply(db_session, cast.loner, changes, Mode.PUSH, plan.plan_token)
        await db_session.commit()
        (journal,) = await journals_of(db_session, b)
        assert (journal.user_id, journal.on_behalf_of_id) == (cast.loner.id, None)
        (audit,) = (
            (
                await db_session.execute(
                    only_own_audit_rows(select(SecurityAuditLog)).where(
                        SecurityAuditLog.event_type == "schedule_applied"
                    )
                )
            )
            .scalars()
            .all()
        )
        assert audit.details.get("autonomous") is True and "on_behalf_of" not in audit.details


# ---------------------------------------------------------------------------
# Conflicts and relation creation
# ---------------------------------------------------------------------------


class TestConflictsAndRelations:
    async def test_a_plain_update_changes_one_issue_and_conflicts_report_it(self, db_session, cast):
        a, b, c = await chain(db_session, cast)
        secret = await dated(db_session, cast, "Quiet harbour plan", dec(6), dec(7), private=True)
        await precedes(db_session, a, secret)
        await _issues.update_with_journal(
            db_session, a, IssueUpdate(due_date=dec(8), lock_version=a.lock_version), cast.alex
        )
        await db_session.commit()
        assert await reread(db_session, b) == [(dec(6), dec(10))]
        found = await _scheduling.conflicts(db_session, cast.alex, [a.id])
        assert [(f.predecessor_ref, f.successor_ref, f.earliest_start, f.start) for f in found] == [
            (a.display_key, b.display_key, dec(9), dec(6))
        ]
        everyone = await _scheduling.conflicts(db_session, cast.world.admin, [a.id])
        assert len(everyone) == 2  # the admin also sees the private successor

    async def test_creating_precedes_moves_start_and_due(self, db_session, cast):
        a = await dated(db_session, cast, "Design", dec(1), dec(5))
        b = await dated(db_session, cast, "Build", dec(2), dec(4))
        c = await dated(db_session, cast, "Test", dec(5), dec(6))
        await precedes(db_session, b, c)
        await RelationService().create(db_session, a, b, "precedes", delay=1, actor=cast.alex)
        await db_session.commit()
        assert await reread(db_session, b, c) == [(dec(7), dec(9)), (dec(10), dec(11))]
        reasons = [await schedule_reason(db_session, j) for j in await journals_of(db_session, b)]
        assert [r for r in reasons if r is not None] == [("follows", "1", a.display_key)]

    async def test_creating_precedes_moves_nothing_when_a_follower_is_not_editable(self, db_session, cast):
        await grant(db_session, cast.alex, cast.world.hidden, ["view_issues"])
        a = await dated(db_session, cast, "Design", dec(1), dec(5))
        b = await dated(db_session, cast, "Build", dec(2), dec(4))
        other = await dated(db_session, cast, "Manufacture", dec(5), dec(6), project=cast.world.hidden)
        await precedes(db_session, b, other)
        relation = await RelationService().create(db_session, a, b, "precedes", actor=cast.alex)
        await db_session.commit()
        assert relation.id is not None
        assert await reread(db_session, b, other) == [(dec(2), dec(4)), (dec(5), dec(6))]

    async def test_creating_a_relation_that_closes_a_mixed_cycle_is_refused(self, db_session, cast):
        a = await dated(db_session, cast, "Plan", dec(1), dec(5))
        b = await dated(db_session, cast, "Phase", None, None)
        child = await dated(db_session, cast, "Phase step", dec(6), dec(9), parent=b)
        await precedes(db_session, child, a)
        with pytest.raises(SchedulingError):
            await RelationService().create(db_session, a, b, "precedes", actor=cast.alex)
