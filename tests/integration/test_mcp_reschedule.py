"""MCP scheduling: ``specivo_reschedule`` (dry run, apply, refusals), dates on the issue tools, audit rows.

The tools run on the server's own entry point with real API keys, so the
acting principal is resolved as for a client: Alex's own key, and a service
account working for Alex (where the "on behalf of" guard can refuse).
Non-admin members only. Every apply is checked by re-reading the issues.
Serial: the MCP tools share process-global state.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp import app as mcp_app
from specivo.mcp.auth import mcp_raw_key_var
from specivo.mcp.register.issues import specivo_create_issue, specivo_update_issue
from specivo.mcp.register.scheduling import specivo_reschedule
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.relation import IssueRelation
from specivo.models.security_audit import SecurityAuditLog
from specivo.models.user import User
from specivo.schemas.issue import IssueCreate
from specivo.services.api_key_service import ApiKeyService
from specivo.services.issue_service import IssueService
from specivo.testing.conftest_base import only_own_audit_rows
from tests.factories.user import ServiceAccountFactory, UserFactory
from tests.integration.link_graph_helpers import World, build_world, grant

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

_EDITING = ["view_issues", "edit_issues", "add_issues", "manage_issue_relations"]


def dec(day: int) -> date:
    return date(2026, 12, day)


@pytest.fixture
def use_test_session(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Run every MCP tool call on the test's rolled-back session."""

    @asynccontextmanager
    async def _session():
        yield db_session

    monkeypatch.setattr(mcp_app, "get_session_factory", lambda: _session)
    token = mcp_raw_key_var.set(None)
    yield
    mcp_raw_key_var.reset(token)


@dataclass
class Cast:
    world: World
    alex: User  # edits home; only views the other project
    bot: User  # a service account working for Alex; edits both projects


@pytest.fixture
async def cast(db_session: AsyncSession, use_test_session: None) -> Cast:
    world = await build_world(db_session, "MRS")
    alex = UserFactory.build(login="mrs_alex", status="active", timezone="Asia/Bangkok")
    db_session.add(alex)
    await db_session.flush()
    bot = ServiceAccountFactory.build(login="mrs_bot", status="active", works_for_id=alex.id)
    db_session.add(bot)
    await db_session.commit()
    await grant(db_session, alex, world.home, _EDITING)
    await grant(db_session, alex, world.hidden, ["view_issues"])
    await grant(db_session, bot, world.home, _EDITING)
    await grant(db_session, bot, world.hidden, _EDITING)
    return Cast(world, alex, bot)


async def as_user(db: AsyncSession, user: User) -> None:
    """Make the next tool calls authenticate with a key of *user*."""
    _key, raw = await ApiKeyService().create_key(db, user_id=user.id, name=f"{user.login}-key")
    await db.commit()
    mcp_raw_key_var.set(raw)


async def dated(
    db: AsyncSession, cast: Cast, subject: str, start: date | None, due: date | None, project=None
) -> Issue:
    project = project or cast.world.home
    created = await IssueService().create(
        db,
        project,
        IssueCreate(
            project_key=project.key, tracker_id=cast.world.tracker_id, subject=subject, start_date=start, due_date=due
        ),
        cast.world.admin,
    )
    await db.commit()
    await db.refresh(created)
    return created


async def precedes(db: AsyncSession, pred: Issue, succ: Issue, delay: int | None = 0) -> None:
    db.add(IssueRelation(issue_from_id=pred.id, issue_to_id=succ.id, relation_type="precedes", delay=delay))
    await db.commit()


async def reread(db: AsyncSession, *issues: Issue) -> list[tuple[date | None, date | None]]:
    out = []
    for item in issues:
        await db.refresh(item)
        out.append((item.start_date, item.due_date))
    return out


async def chain(db: AsyncSession, cast: Cast) -> tuple[Issue, Issue, Issue]:
    a = await dated(db, cast, "Lay the foundation", dec(1), dec(5))
    b = await dated(db, cast, "Raise the walls", dec(6), dec(10))
    c = await dated(db, cast, "Fit the roof", dec(11), dec(12))
    await precedes(db, a, b, 0)
    await precedes(db, b, c, 2)
    return a, b, c


def token_of(text: str) -> str:
    (line,) = [line for line in text.splitlines() if line.startswith("plan_token: ")]
    return line.removeprefix("plan_token: ")


class TestReschedule:
    async def test_dry_run_prints_each_move_and_a_token_then_apply_moves_them(self, db_session, cast):
        a, b, c = await chain(db_session, cast)
        await as_user(db_session, cast.alex)
        preview = await specivo_reschedule(issue_ref=a.display_key, due_date="2026-12-08")
        assert f"{a.display_key} 2026-12-01..2026-12-05 -> 2026-12-01..2026-12-08 (requested): Lay the foundation" in (
            preview
        )
        assert (
            f"{b.display_key} 2026-12-06..2026-12-10 -> 2026-12-09..2026-12-13 (follows {a.display_key}, delay 0)"
            ": Raise the walls" in preview
        )
        assert (
            f"{c.display_key} 2026-12-11..2026-12-12 -> 2026-12-16..2026-12-17 (follows {b.display_key}, delay 2)"
            in preview
        )
        assert "dry run, nothing changed" in preview
        assert await reread(db_session, a, b, c) == [(dec(1), dec(5)), (dec(6), dec(10)), (dec(11), dec(12))]

        applied = await specivo_reschedule(
            issue_ref=a.display_key, due_date="2026-12-08", dry_run=False, plan_token=token_of(preview)
        )
        assert applied.startswith("Rescheduled 3 issue(s) (mode push):")
        assert await reread(db_session, a, b, c) == [(dec(1), dec(8)), (dec(9), dec(13)), (dec(16), dec(17))]

    async def test_a_wrong_token_is_plan_changed_and_moves_nothing(self, db_session, cast):
        a, b, c = await chain(db_session, cast)
        await as_user(db_session, cast.alex)
        with pytest.raises(ToolError, match="plan_changed") as caught:
            await specivo_reschedule(issue_ref=a.display_key, due_date="2026-12-08", dry_run=False, plan_token="0" * 64)
        assert "dry_run=true" in str(caught.value)
        assert await reread(db_session, a, b, c) == [(dec(1), dec(5)), (dec(6), dec(10)), (dec(11), dec(12))]

    async def test_apply_without_a_token_is_refused(self, db_session, cast):
        a, _b, _c = await chain(db_session, cast)
        await as_user(db_session, cast.alex)
        with pytest.raises(ToolError, match="plan_token is required"):
            await specivo_reschedule(issue_ref=a.display_key, due_date="2026-12-08", dry_run=False)
        assert await reread(db_session, a) == [(dec(1), dec(5))]

    async def test_a_malformed_date_names_the_field(self, db_session, cast):
        a, _b, _c = await chain(db_session, cast)
        await as_user(db_session, cast.alex)
        with pytest.raises(ToolError, match="due_date must be an ISO date"):
            await specivo_reschedule(issue_ref=a.display_key, due_date="8 Dec")

    @pytest.mark.parametrize("value", ["20261208", "2026-W50-1"])
    async def test_only_the_yyyy_mm_dd_shape_is_a_date(self, db_session, cast, value):
        a, _b, _c = await chain(db_session, cast)
        await as_user(db_session, cast.alex)
        with pytest.raises(ToolError, match="due_date must be an ISO date"):
            await specivo_reschedule(issue_ref=a.display_key, due_date=value)

    async def test_an_empty_date_is_refused_not_kept(self, db_session, cast):
        a, _b, _c = await chain(db_session, cast)
        await as_user(db_session, cast.alex)
        with pytest.raises(ToolError, match="clear it with specivo_update_issue"):
            await specivo_reschedule(issue_ref=a.display_key, start_date="")

    async def test_audit_rows_for_the_dry_run_the_apply_and_the_cascade(self, db_session, cast):
        a, b, c = await chain(db_session, cast)
        ids = sorted([a.id, b.id, c.id])
        await as_user(db_session, cast.alex)
        preview = await specivo_reschedule(issue_ref=a.display_key, due_date="2026-12-08")
        await specivo_reschedule(
            issue_ref=a.display_key, due_date="2026-12-08", dry_run=False, plan_token=token_of(preview)
        )
        rows = (
            (
                await db_session.execute(
                    only_own_audit_rows(select(SecurityAuditLog)).where(SecurityAuditLog.user_id == cast.alex.id)
                )
            )
            .scalars()
            .all()
        )
        tool_rows = [
            (r.event_type, r.details["dry_run"], r.details["moved"])
            for r in rows
            if (r.details or {}).get("tool") == "reschedule"
        ]
        assert sorted(tool_rows) == [("issue_read", True, 3), ("issue_updated", False, 3)]
        (applied,) = [r for r in rows if r.event_type == "schedule_applied"]
        assert (applied.details["moved"], applied.details["mode"], applied.details["requested"]) == (3, "push", [a.id])
        assert applied.details["moved_ids"] == ids


class TestOnBehalfOf:
    async def test_an_issue_the_person_may_not_edit_is_blocked_and_nothing_moves(self, db_session, cast):
        lead = await dated(db_session, cast, "Design", dec(1), dec(5))
        other = await dated(db_session, cast, "Manufacture", dec(6), dec(9), project=cast.world.hidden)
        await precedes(db_session, lead, other)
        lead_key, other_key = lead.display_key, other.display_key  # the refusal rolls back (and expires) them
        await as_user(db_session, cast.bot)
        preview = await specivo_reschedule(issue_ref=lead_key, due_date="2026-12-07")
        assert f"blocked: {other_key} (on_behalf_of_not_permitted)" in preview
        assert "Cannot be applied while anything is blocked" in preview
        with pytest.raises(ToolError, match="cascade_blocked") as caught:
            await specivo_reschedule(
                issue_ref=lead_key, due_date="2026-12-07", dry_run=False, plan_token=token_of(preview)
            )
        assert f"blocked: {other_key} (on_behalf_of_not_permitted)" in str(caught.value)
        assert await reread(db_session, lead, other) == [(dec(1), dec(5)), (dec(6), dec(9))]

    async def test_a_refused_apply_still_leaves_its_tool_row(self, db_session, cast):
        """The refused call is rolled back, then its tool row is written and committed."""
        lead = await dated(db_session, cast, "Design", dec(1), dec(5))
        other = await dated(db_session, cast, "Manufacture", dec(6), dec(9), project=cast.world.hidden)
        await precedes(db_session, lead, other)
        lead_key, bot_id = lead.display_key, cast.bot.id
        await as_user(db_session, cast.bot)
        preview = await specivo_reschedule(issue_ref=lead_key, due_date="2026-12-07")
        with pytest.raises(ToolError, match="cascade_blocked"):
            await specivo_reschedule(
                issue_ref=lead_key, due_date="2026-12-07", dry_run=False, plan_token=token_of(preview)
            )
        rows = (
            (
                await db_session.execute(
                    only_own_audit_rows(select(SecurityAuditLog)).where(SecurityAuditLog.user_id == bot_id)
                )
            )
            .scalars()
            .all()
        )
        tool_rows = sorted(
            (r.event_type, r.details["dry_run"], r.details.get("refused"))
            for r in rows
            if (r.details or {}).get("tool") == "reschedule"
        )
        assert ("issue_updated", False, "cascade_blocked") in tool_rows
        assert "Manufacture" not in str([r.details for r in rows])

    async def test_the_tool_shares_the_per_user_apply_budget(self, db_session, cast, monkeypatch):
        """A refused apply tells whether a hidden issue would move, so MCP is metered like REST."""
        from specivo.services import scheduling_requests

        monkeypatch.setattr(scheduling_requests, "APPLY_RATE_LIMIT", (f"schedule_apply_t{cast.bot.id}", 1, 60))
        lead_key = (await dated(db_session, cast, "Design", dec(1), dec(5))).display_key
        await as_user(db_session, cast.bot)
        for expected in ("plan_changed", "Too many schedule requests"):
            with pytest.raises(ToolError, match=expected):
                await specivo_reschedule(issue_ref=lead_key, due_date="2026-12-07", dry_run=False, plan_token="stale")

    async def test_a_requested_issue_the_person_may_not_edit_is_refused(self, db_session, cast):
        other = await dated(db_session, cast, "Manufacture", dec(6), dec(9), project=cast.world.hidden)
        await as_user(db_session, cast.bot)
        with pytest.raises(ToolError, match="may not make this change"):
            await specivo_reschedule(issue_ref=other.display_key, due_date="2026-12-12")
        assert await reread(db_session, other) == [(dec(6), dec(9))]

    async def test_an_applied_cascade_records_the_agent_and_the_person(self, db_session, cast):
        a, b, c = await chain(db_session, cast)
        await as_user(db_session, cast.bot)
        preview = await specivo_reschedule(issue_ref=a.display_key, due_date="2026-12-08")
        await specivo_reschedule(
            issue_ref=a.display_key, due_date="2026-12-08", dry_run=False, plan_token=token_of(preview)
        )
        assert await reread(db_session, a, b, c) == [(dec(1), dec(8)), (dec(9), dec(13)), (dec(16), dec(17))]
        for item in (a, b, c):
            (journal,) = (await db_session.execute(select(Journal).where(Journal.issue_id == item.id))).scalars().all()
            assert (journal.user_id, journal.on_behalf_of_id) == (cast.bot.id, cast.alex.id)
        (applied,) = (
            (
                await db_session.execute(
                    only_own_audit_rows(select(SecurityAuditLog)).where(
                        SecurityAuditLog.event_type == "schedule_applied", SecurityAuditLog.user_id == cast.bot.id
                    )
                )
            )
            .scalars()
            .all()
        )
        assert applied.details["on_behalf_of"] == cast.alex.id


class TestIssueToolDates:
    async def test_create_sets_dates_and_update_sets_and_clears_them(self, db_session, cast):
        await as_user(db_session, cast.alex)
        created = await specivo_create_issue(
            project_key=cast.world.home.key,
            tracker_id=cast.world.tracker_id,
            subject="Paint the hall",
            start_date="2026-12-03",
            due_date="2026-12-08",
        )
        assert "Dates: 2026-12-03..2026-12-08" in created
        key = created.split()[2].rstrip(":")
        issue = await IssueService().get_by_display_key(db_session, key, user=cast.world.admin)
        assert await reread(db_session, issue) == [(dec(3), dec(8))]

        moved = await specivo_update_issue(issue_ref=key, due_date="2026-12-10")
        assert "Dates: 2026-12-03..2026-12-10" in moved
        assert await reread(db_session, issue) == [(dec(3), dec(10))]
        cleared = await specivo_update_issue(issue_ref=key, start_date="")
        assert "Dates: none..2026-12-10" in cleared
        assert await reread(db_session, issue) == [(None, dec(10))]

    async def test_update_moves_only_the_issue_and_prints_the_conflict(self, db_session, cast):
        a, b, c = await chain(db_session, cast)
        await as_user(db_session, cast.alex)
        text = await specivo_update_issue(issue_ref=a.display_key, due_date="2026-12-08")
        assert (
            f"Schedule conflicts: {b.display_key} starts 2026-12-06, before 2026-12-09 "
            f"(follows {a.display_key}, delay 0). To move the followers, preview "
            f'specivo_reschedule(issue_ref="{a.display_key}").'
        ) in text
        assert await reread(db_session, a, b, c) == [(dec(1), dec(8)), (dec(6), dec(10)), (dec(11), dec(12))]
        # The reschedule the line points at, with the dates the issue has now, moves the followers.
        preview = await specivo_reschedule(issue_ref=a.display_key)
        await specivo_reschedule(issue_ref=a.display_key, dry_run=False, plan_token=token_of(preview))
        assert await reread(db_session, b, c) == [(dec(9), dec(13)), (dec(16), dec(17))]

    async def test_a_bangkok_agent_s_date_is_stored_as_sent(self, db_session, cast):
        a = await dated(db_session, cast, "Survey", dec(1), dec(5))
        await as_user(db_session, cast.alex)
        await specivo_update_issue(issue_ref=a.display_key, due_date="2026-12-08")
        assert await reread(db_session, a) == [(dec(1), dec(8))]

    async def test_an_update_without_dates_prints_no_date_line(self, db_session, cast):
        a, _b, _c = await chain(db_session, cast)
        await as_user(db_session, cast.alex)
        text = await specivo_update_issue(issue_ref=a.display_key, done_ratio=10)
        assert "Dates:" not in text and "Schedule conflicts" not in text

    async def test_a_start_after_the_due_date_is_refused_on_create_and_update(self, db_session, cast):
        a = await dated(db_session, cast, "Survey", dec(1), dec(5))
        project_key, tracker_id = cast.world.home.key, cast.world.tracker_id
        await as_user(db_session, cast.alex)
        with pytest.raises(ToolError, match="start date would be after the due date"):
            await specivo_update_issue(issue_ref=a.display_key, start_date="2026-12-07")
        assert await reread(db_session, a) == [(dec(1), dec(5))]
        with pytest.raises(ToolError, match="start date would be after the due date"):
            await specivo_create_issue(
                project_key=project_key,
                tracker_id=tracker_id,
                subject="Backwards",
                start_date="2026-12-09",
                due_date="2026-12-08",
            )

    async def test_a_malformed_date_on_update_changes_nothing(self, db_session, cast):
        a = await dated(db_session, cast, "Survey", dec(1), dec(5))
        await as_user(db_session, cast.alex)
        with pytest.raises(ToolError, match="start_date must be an ISO date"):
            await specivo_update_issue(issue_ref=a.display_key, start_date="2026/12/02")
        assert await reread(db_session, a) == [(dec(1), dec(5))]
