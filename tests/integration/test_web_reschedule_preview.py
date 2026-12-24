"""The web side of the reschedule preview: the dialog's plan partial, the issue page's dates and conflict notice,
and the issue list's bulk date form.

The plan partial is checked for what the dialog shows (keys, old and new dates
in the reader's language, the reason, blocked issues, the hidden count) and for
what it must never show: a hidden issue's key or subject. Permission cases use
non-admin members: Alex edits, Priya only views.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.i18n import format_date
from specivo.models.issue import Issue
from specivo.models.lookups import Tracker
from specivo.models.relation import IssueRelation
from specivo.models.user import User
from specivo.schemas.issue import IssueCreate
from specivo.schemas.scheduling import BlockedIssueOut, MaybeMoveOut, ScheduledMoveOut, SchedulePlanOut
from specivo.services.auth_service import _make_access_token
from specivo.services.issue_service import IssueService
from specivo.web.deps import get_templates
from specivo.web.issue_schedule import plan_view
from tests.factories.user import UserFactory
from tests.integration.link_graph_helpers import World, build_world, grant

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

_EDITING = ["view_issues", "add_issues", "edit_issues", "manage_issue_relations"]
_SECRET = "Quiet lighthouse plan"
_PARTIAL = "/partials/scheduling/preview/"


def dec(day: int) -> date:
    return date(2026, 12, day)


@dataclass
class Cast:
    world: World
    alex: User  # edits issues in the home project
    priya: User  # views the home project only


@pytest.fixture
async def cast(db_session: AsyncSession) -> Cast:
    world = await build_world(db_session, "RSP")
    alex = UserFactory.build(login="rsp_alex", status="active", timezone="Asia/Bangkok")
    priya = UserFactory.build(login="rsp_priya", status="active")
    db_session.add_all([alex, priya])
    await db_session.commit()
    await grant(db_session, alex, world.home, _EDITING)
    await grant(db_session, priya, world.home, ["view_issues"])
    return Cast(world, alex, priya)


def bearer(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {_make_access_token(user, get_settings())}"}


def cookie(user: User) -> dict[str, str]:
    return {"access_token": _make_access_token(user, get_settings())}


async def dated(db: AsyncSession, cast: Cast, subject: str, start: date | None, due: date | None, **kw) -> Issue:
    project = cast.world.home
    created = await IssueService().create(
        db,
        project,
        IssueCreate(
            project_key=project.key,
            tracker_id=cast.world.tracker_id,
            subject=subject,
            start_date=start,
            due_date=due,
            **kw,
        ),
        cast.world.admin,
    )
    await db.commit()
    await db.refresh(created)
    return created


async def link(db: AsyncSession, pred: Issue, succ: Issue, delay: int | None = 0) -> None:
    db.add(IssueRelation(issue_from_id=pred.id, issue_to_id=succ.id, relation_type="precedes", delay=delay))
    await db.commit()


async def chain(db: AsyncSession, cast: Cast) -> tuple[Issue, Issue, Issue]:
    a = await dated(db, cast, "Lay the foundation", dec(1), dec(5))
    b = await dated(db, cast, "Raise the walls", dec(6), dec(10))
    c = await dated(db, cast, "Fit the roof", dec(13), dec(14))
    await link(db, a, b, 0)
    await link(db, b, c, 2)
    return a, b, c


def due_change(issue: Issue, due: str) -> dict:
    return {"changes": [{"issue": issue.display_key, "due_date": due}]}


def rows(html: str) -> dict[str, str]:
    """Each table row's HTML by its issue key."""
    return dict(re.findall(r'<tr [^>]*data-issue="([^"]+)"[^>]*>(.*?)</tr>', html, flags=re.S))


def attr(html: str, name: str) -> str:
    match = re.search(rf'{name}="([^"]*)"', html)
    assert match, f"{name} not in the fragment"
    return match.group(1)


def text(html: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html)).strip()


# ---------------------------------------------------------------------------
# The plan partial
# ---------------------------------------------------------------------------


class TestPlanPartial:
    async def test_lists_every_move_with_old_and_new_dates_and_the_reason(self, client: AsyncClient, db_session, cast):
        a, b, c = await chain(db_session, cast)
        resp = await client.post(_PARTIAL, json=due_change(a, "2026-12-08"), headers=bearer(cast.alex))
        assert resp.status_code == 200, resp.text
        html = resp.text
        by_key = rows(html)
        assert list(by_key) == [a.display_key, b.display_key, c.display_key]
        # The successor: Dec 6-10 moves three days to Dec 9-13, because it follows A.
        b_text = text(by_key[b.display_key])
        for day in (6, 9, 10, 13):
            assert format_date(dec(day), locale="en") in b_text
        assert f"Follows {a.display_key}" in b_text
        assert "3 days later" in b_text
        # The next one keeps its two-day gap: Dec 13-14 moves to Dec 16-17.
        c_text = text(by_key[c.display_key])
        assert format_date(dec(16), locale="en") in c_text and format_date(dec(17), locale="en") in c_text
        assert "2 days gap" in c_text
        assert "Your change" in text(by_key[a.display_key])
        assert attr(html, "data-applicable") == "true"
        assert attr(html, "data-simple") == "false"
        assert attr(html, "data-apply-label") == "Apply to 3 issues"
        # What the reloaded page confirms: the whole cascade, or only the requested issue.
        assert attr(html, "data-saved-all") == "Dates saved: 3 issues moved."
        assert attr(html, "data-saved-only") == "Dates saved: 1 issue moved."
        assert attr(html, "data-plan-token")
        assert "This change also moves 2 other issues." in text(html)

    async def test_the_token_applies_through_the_api(self, client: AsyncClient, db_session, cast):
        a, b, c = await chain(db_session, cast)
        change = due_change(a, "2026-12-08")
        preview = await client.post(_PARTIAL, json=change, headers=bearer(cast.alex))
        token = attr(preview.text, "data-plan-token")
        applied = await client.post(
            "/api/v1/scheduling/apply/", json={**change, "plan_token": token}, headers=bearer(cast.alex)
        )
        assert applied.status_code == 200, applied.text
        for issue in (a, b, c):
            await db_session.refresh(issue)
        assert [(i.start_date, i.due_date) for i in (a, b, c)] == [
            (dec(1), dec(8)),
            (dec(9), dec(13)),
            (dec(16), dec(17)),
        ]

    async def test_a_change_that_moves_nothing_else_is_simple(self, client: AsyncClient, db_session, cast):
        alone = await dated(db_session, cast, "Order the bricks", dec(1), dec(3))
        resp = await client.post(_PARTIAL, json=due_change(alone, "2026-12-04"), headers=bearer(cast.alex))
        assert resp.status_code == 200
        assert attr(resp.text, "data-simple") == "true"
        assert attr(resp.text, "data-apply-label") == "Apply to 1 issue"
        assert attr(resp.text, "data-saved-only") == "Dates saved: 1 issue moved."
        assert "No other issue moves." in text(resp.text)

    async def test_two_changes_with_a_shared_successor_move_it_once(self, client: AsyncClient, db_session, cast):
        left = await dated(db_session, cast, "Left wing", dec(1), dec(4))
        right = await dated(db_session, cast, "Right wing", dec(1), dec(5))
        roof = await dated(db_session, cast, "Roof", dec(6), dec(8))
        await link(db_session, left, roof)
        await link(db_session, right, roof)
        changes = {
            "changes": [
                {"issue": left.display_key, "due_date": "2026-12-09"},
                {"issue": right.display_key, "due_date": "2026-12-09"},
            ]
        }
        resp = await client.post(_PARTIAL, json=changes, headers=bearer(cast.alex))
        assert resp.status_code == 200
        keys = list(rows(resp.text))
        assert keys.count(roof.display_key) == 1
        assert set(keys) == {left.display_key, right.display_key, roof.display_key}
        roof_text = text(rows(resp.text)[roof.display_key])
        assert attr(resp.text, "data-saved-all") == "Dates saved: 3 issues moved."
        assert attr(resp.text, "data-saved-only") == "Dates saved: 2 issues moved."
        assert format_date(dec(10), locale="en") in roof_text and format_date(dec(12), locale="en") in roof_text

    @pytest.mark.parametrize("due", ["2026-12-05", "2026-12-07"])
    async def test_a_hidden_successor_is_only_flagged_whether_it_would_move_or_not(
        self, client: AsyncClient, db_session, cast, due: str
    ):
        """A due date of the 5th moves nothing hidden, the 7th would: the dialog says the same either way."""
        a = await dated(db_session, cast, "Design", dec(1), dec(4))
        secret = await dated(db_session, cast, _SECRET, dec(6), dec(9), is_private=True)
        await link(db_session, a, secret)
        resp = await client.post(_PARTIAL, json=due_change(a, due), headers=bearer(cast.alex))
        assert resp.status_code == 200
        assert "Issues you cannot see follow this change." in text(resp.text)
        assert "No other issue you can see moves." in text(resp.text)
        assert attr(resp.text, "data-applicable") == "true"
        assert attr(resp.text, "data-simple") == "false"
        assert secret.display_key not in resp.text and _SECRET not in resp.text

    async def test_a_follower_behind_a_hidden_issue_may_move_without_dates(self, client: AsyncClient, db_session, cast):
        a = await dated(db_session, cast, "Design", dec(1), dec(5))
        secret = await dated(db_session, cast, _SECRET, dec(6), dec(9), is_private=True)
        after = await dated(db_session, cast, "Review", dec(10), dec(11))
        await link(db_session, a, secret)
        await link(db_session, secret, after, 3)
        resp = await client.post(_PARTIAL, json=due_change(a, "2026-12-07"), headers=bearer(cast.alex))
        assert resp.status_code == 200
        assert after.display_key not in rows(resp.text)
        may_move = re.search(r'data-testid="reschedule-may-move">(.*?)</div>', resp.text, flags=re.S)
        assert may_move and after.display_key in may_move.group(1) and "Review" in may_move.group(1)
        assert format_date(dec(10), locale="en") not in may_move.group(1)
        assert "Other issues may move" in text(resp.text)
        assert secret.display_key not in resp.text and _SECRET not in resp.text

    async def test_a_visible_successor_the_reader_may_not_edit_is_blocked(self, client: AsyncClient, db_session, cast):
        lead = await dated(db_session, cast, "Design", dec(1), dec(5))
        other_project = cast.world.hidden
        other = await IssueService().create(
            db_session,
            other_project,
            IssueCreate(
                project_key=other_project.key,
                tracker_id=cast.world.tracker_id,
                subject="Manufacture",
                start_date=dec(6),
                due_date=dec(9),
            ),
            cast.world.admin,
        )
        await db_session.commit()
        await link(db_session, lead, other)
        await grant(db_session, cast.alex, other_project, ["view_issues"])
        resp = await client.post(_PARTIAL, json=due_change(lead, "2026-12-07"), headers=bearer(cast.alex))
        assert resp.status_code == 200
        blocked = re.search(r'data-testid="reschedule-blocked">(.*?)</div>', resp.text, flags=re.S)
        assert blocked
        assert other.display_key in blocked.group(1) and "Manufacture" in blocked.group(1)
        assert "You may not edit this issue." in text(blocked.group(1))
        assert attr(resp.text, "data-applicable") == "false"

    async def test_dates_follow_the_reader_s_language(self, client: AsyncClient, db_session, cast):
        a, b, _c = await chain(db_session, cast)
        cast.alex.language = "th"
        await db_session.commit()
        resp = await client.post(_PARTIAL, json=due_change(a, "2026-12-08"), headers=bearer(cast.alex))
        assert resp.status_code == 200
        b_html = rows(resp.text)[b.display_key]
        assert format_date(dec(9), locale="th") in b_html
        assert format_date(dec(9), locale="en") not in b_html
        # The confirmation after the reload is in the reader's language too.
        assert attr(resp.text, "data-saved-all") == "บันทึกวันที่แล้ว: ย้าย 3 งาน"

    async def test_a_viewer_is_refused_and_nothing_is_rendered(self, client: AsyncClient, db_session, cast):
        a, _b, _c = await chain(db_session, cast)
        resp = await client.post(_PARTIAL, json=due_change(a, "2026-12-08"), headers=bearer(cast.priya))
        assert resp.status_code == 403
        assert "reschedule-plan" not in resp.text

    async def test_anonymous_is_refused(self, client: AsyncClient, db_session, cast):
        a, _b, _c = await chain(db_session, cast)
        resp = await client.post(_PARTIAL, json=due_change(a, "2026-12-08"), follow_redirects=False)
        assert resp.status_code in (302, 303, 307)
        assert "/login/" in resp.headers["location"]

    async def test_a_subject_with_markup_comes_back_escaped(self, client: AsyncClient, db_session, cast):
        # The dialog puts the fragment in the page: escaping is what keeps a subject from running.
        a = await dated(db_session, cast, "Design", dec(1), dec(5))
        b = await dated(db_session, cast, "<img src=x onerror=alert(1)>", dec(6), dec(9))
        await link(db_session, a, b)
        resp = await client.post(_PARTIAL, json=due_change(a, "2026-12-07"), headers=bearer(cast.alex))
        assert resp.status_code == 200
        assert "<img" not in resp.text
        assert "&lt;img src=x onerror=alert(1)&gt;" in rows(resp.text)[b.display_key]

    async def test_a_session_cookie_without_the_csrf_token_is_refused(
        self, unauth_client: AsyncClient, db_session, cast
    ):
        a, b, _c = await chain(db_session, cast)
        unauth_client.cookies.set("access_token", cookie(cast.alex)["access_token"])
        resp = await unauth_client.post(_PARTIAL, json=due_change(a, "2026-12-08"))
        assert resp.status_code == 403
        assert "CSRF" in resp.json()["detail"]
        assert b.display_key not in resp.text

    async def test_a_stale_lock_version_is_the_api_s_409(self, client: AsyncClient, db_session, cast):
        a, b, _c = await chain(db_session, cast)
        stale = {"changes": [{"issue": a.display_key, "due_date": "2026-12-08", "lock_version": a.lock_version + 1}]}
        resp = await client.post(_PARTIAL, json=stale, headers=bearer(cast.alex))
        assert resp.status_code == 409
        assert resp.json()["errors"][0]["code"] == "conflict_lock_version"
        assert b.display_key not in resp.text
        current = {"changes": [{"issue": a.display_key, "due_date": "2026-12-08", "lock_version": a.lock_version}]}
        resp = await client.post(_PARTIAL, json=current, headers=bearer(cast.alex))
        assert resp.status_code == 200 and b.display_key in rows(resp.text)

    async def test_bad_dates_are_the_api_s_422(self, client: AsyncClient, db_session, cast):
        a, _b, _c = await chain(db_session, cast)
        bad = {"changes": [{"issue": a.display_key, "start_date": "2026-12-09", "due_date": "2026-12-02"}]}
        resp = await client.post(_PARTIAL, json=bad, headers=bearer(cast.alex))
        assert resp.status_code == 422


class TestPlanTemplate:
    """The fragment rendered from a plan fixture: counts, blocked reasons, escaping."""

    def _render(self, plan: SchedulePlanOut, requested: set[str]) -> str:
        template = get_templates().env.get_template("pages/_reschedule_preview_plan.html")
        return template.render(base="", **plan_view(plan, requested))

    def _move(self, key: str, subject: str, because: str, **kw) -> ScheduledMoveOut:
        return ScheduledMoveOut(
            issue=key,
            subject=subject,
            old_start_date=dec(6),
            old_due_date=dec(10),
            start_date=dec(8),
            due_date=dec(12),
            delta_days=2,
            because=because,
            **kw,
        )

    async def test_moves_blocked_may_move_and_the_hidden_flag(self):
        plan = SchedulePlanOut(
            mode="push",
            applied=False,
            applicable=False,
            moves=[
                self._move("ACME-1", "Plan the launch", "requested"),
                self._move("ACME-2", "<script>alert(1)</script>", "follows", because_issue="ACME-1", delay=1),
            ],
            derived=[self._move("ACME-9", "Launch", "parent")],
            blocked=[
                BlockedIssueOut(issue="ACME-3", subject="Print flyers", reason="not_permitted"),
                BlockedIssueOut(issue="ACME-4", subject="Book venue", reason="workflow_rule", message="Closed stage"),
            ],
            may_move=[MaybeMoveOut(issue="ACME-7", subject="Order banners")],
            hidden_affected=True,
            conflicts_remaining=[],
            plan_token="t0ken",
        )
        html = self._render(plan, {"ACME-1"})
        assert list(rows(html)) == ["ACME-1", "ACME-2"]
        assert "<script>alert(1)</script>" not in html
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
        assert "1 day gap" in text(rows(html)["ACME-2"])
        assert "Issues you cannot see follow this change." in text(html)
        assert "ACME-7" in html and "Order banners" in html and "ACME-7" not in rows(html)
        assert "You may not edit this issue." in text(html)
        assert "Closed stage" in text(html)
        assert "ACME-9" in html  # the parent whose dates follow
        assert attr(html, "data-applicable") == "false"
        assert attr(html, "data-simple") == "false"
        assert attr(html, "data-apply-label") == "Apply to 2 issues"
        assert "Nothing will move" in text(html)

    async def test_only_requested_moves_and_nothing_blocked_is_simple(self):
        plan = SchedulePlanOut(
            mode="push",
            applied=False,
            applicable=True,
            moves=[self._move("ACME-1", "Plan", "requested"), self._move("ACME-5", "Other", "requested")],
            derived=[],
            blocked=[],
            may_move=[],
            hidden_affected=False,
            conflicts_remaining=[],
            plan_token="t",
        )
        assert attr(self._render(plan, {"ACME-1", "ACME-5"}), "data-simple") == "true"
        hidden = plan.model_copy(update={"hidden_affected": True})
        assert attr(self._render(hidden, {"ACME-1", "ACME-5"}), "data-simple") == "false"


# ---------------------------------------------------------------------------
# The issue page: dates, the dialog, the conflict notice
# ---------------------------------------------------------------------------


class TestIssuePage:
    async def test_an_editor_gets_the_date_fields_and_the_dialog(self, client: AsyncClient, db_session, cast):
        a, _b, _c = await chain(db_session, cast)
        resp = await client.get(f"/issue/{a.display_key}/", cookies=cookie(cast.alex))
        assert resp.status_code == 200
        assert 'data-testid="issue-due-date"' in resp.text
        assert 'x-ref="dueDate" data-sp-date-field' in resp.text
        assert '@blur="commitDates($event)"' in resp.text
        assert 'data-testid="reschedule-dialog"' in resp.text

    async def test_a_viewer_without_edit_issues_has_no_editable_date_field(self, client: AsyncClient, db_session, cast):
        a, _b, _c = await chain(db_session, cast)
        resp = await client.get(f"/issue/{a.display_key}/", cookies=cookie(cast.priya))
        assert resp.status_code == 200
        assert 'data-testid="issue-due-date"' not in resp.text
        assert 'data-testid="issue-start-date"' not in resp.text
        assert 'data-testid="issue-due-date-text"' in resp.text
        assert 'data-testid="reschedule-dialog"' not in resp.text

    async def test_the_conflict_notice_names_the_predecessor_and_the_fix(self, client: AsyncClient, db_session, cast):
        a = await dated(db_session, cast, "Pour concrete", dec(1), dec(7))
        b = await dated(db_session, cast, "Build frame", dec(6), dec(9))
        await link(db_session, a, b)
        resp = await client.get(f"/issue/{b.display_key}/", cookies=cookie(cast.alex))
        # The conflict check reads in a session of its own: the page's issue keeps what it loaded.
        assert resp.status_code == 200
        tracker = await db_session.get(Tracker, cast.world.tracker_id)
        assert tracker is not None and tracker.name in resp.text
        notice = re.search(r'data-testid="schedule-conflict">(.*?)</div>\s*</div>', resp.text, flags=re.S)
        assert notice, "no conflict notice"
        assert f"Starts before {a.display_key} ends, 2 days short" in text(notice.group(1))
        fix = re.search(r"data-sp-reschedule='([^']+)'", resp.text)
        assert fix
        # The smallest move: start on Dec 8, keeping the four-day duration.
        assert json.loads(fix.group(1)) == {
            "changes": [{"issue": b.display_key, "start_date": "2026-12-08", "due_date": "2026-12-11"}]
        }

    async def test_a_viewer_sees_the_notice_without_the_fix(self, client: AsyncClient, db_session, cast):
        a = await dated(db_session, cast, "Pour concrete", dec(1), dec(7))
        b = await dated(db_session, cast, "Build frame", dec(6), dec(9))
        await link(db_session, a, b)
        resp = await client.get(f"/issue/{b.display_key}/", cookies=cookie(cast.priya))
        assert 'data-testid="schedule-conflict"' in resp.text
        assert "data-sp-reschedule" not in resp.text

    async def test_no_notice_without_a_conflict(self, client: AsyncClient, db_session, cast):
        _a, b, _c = await chain(db_session, cast)
        resp = await client.get(f"/issue/{b.display_key}/", cookies=cookie(cast.alex))
        assert 'data-testid="schedule-conflict"' not in resp.text

    async def test_a_hidden_predecessor_gives_no_notice(self, client: AsyncClient, db_session, cast):
        secret = await dated(db_session, cast, _SECRET, dec(1), dec(9), is_private=True)
        b = await dated(db_session, cast, "Build frame", dec(6), dec(9))
        await link(db_session, secret, b)
        resp = await client.get(f"/issue/{b.display_key}/", cookies=cookie(cast.alex))
        assert 'data-testid="schedule-conflict"' not in resp.text
        assert secret.display_key not in resp.text and _SECRET not in resp.text

    async def test_the_edit_form_includes_the_dialog(self, client: AsyncClient, db_session, cast):
        a, _b, _c = await chain(db_session, cast)
        resp = await client.get(f"/issue/{a.display_key}/edit/", cookies=cookie(cast.alex))
        assert resp.status_code == 200
        assert 'data-testid="reschedule-dialog"' in resp.text
        assert 'x-ref="dueDate"' in resp.text


# ---------------------------------------------------------------------------
# The issue list: bulk date form
# ---------------------------------------------------------------------------


class TestIssueList:
    async def test_an_editor_gets_checkboxes_and_the_date_form(self, client: AsyncClient, db_session, cast):
        a, _b, _c = await chain(db_session, cast)
        resp = await client.get(f"/projects/{cast.world.home.key}/issues/?view=list", cookies=cookie(cast.alex))
        assert resp.status_code == 200
        assert 'data-testid="bulk-dates"' in resp.text
        assert f'name="issue" value="{a.display_key}" data-issue-id="{a.id}"' in resp.text
        assert 'data-testid="reschedule-dialog"' in resp.text

    async def test_the_date_form_starts_hidden_with_its_live_region_outside(
        self, client: AsyncClient, db_session, cast
    ):
        """Nothing is ticked on load: the toolbar is hidden; the status line it updates is not inside it."""
        await chain(db_session, cast)
        resp = await client.get(f"/projects/{cast.world.home.key}/issues/?view=list", cookies=cookie(cast.alex))
        form = re.search(r'<form[^>]*id="sp-bulk-dates"[^>]*>', resp.text)
        assert form is not None
        assert re.search(r"\shidden(\s|>)", form.group(0)), form.group(0)
        live = resp.text.index('data-testid="bulk-dates-live"')
        assert 'role="status"' in resp.text[resp.text.rindex("<p", 0, live) : live]
        assert live < form.start()

    async def test_a_viewer_gets_neither(self, client: AsyncClient, db_session, cast):
        await chain(db_session, cast)
        resp = await client.get(f"/projects/{cast.world.home.key}/issues/?view=list", cookies=cookie(cast.priya))
        assert resp.status_code == 200
        assert 'data-testid="bulk-dates"' not in resp.text
        assert 'name="issue"' not in resp.text

    async def test_the_table_partial_keeps_the_checkboxes(self, client: AsyncClient, db_session, cast):
        a, _b, _c = await chain(db_session, cast)
        resp = await client.get(f"/partials/issues/table/?project_key={cast.world.home.key}", cookies=cookie(cast.alex))
        assert resp.status_code == 200
        assert f'value="{a.display_key}"' in resp.text
