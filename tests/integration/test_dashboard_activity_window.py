"""The dashboard journal feed: time windows, the joined visibility rule, and large project sets.

The feed reads the newest journals within 7 days, then 90 days, then without
bound, until a window holds a full page. These tests pin that the rows, their
order and what each viewer may see are exactly what the plain query (no
window, ``issue_id IN (visible issues)``) returns: for an administrator, a
member whose role shows only their own issues, a member who sees all, a
non-member of a public project and someone with no project. Journals are
spread over years, with private issues, private notes and wiki edits. The
page size is shrunk so the windows are actually widened.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
import pytest_asyncio
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.models.issue import Issue
from specivo.models.journal import Journal
from specivo.models.user import User
from specivo.models.wiki import Wiki, WikiPage
from specivo.services import dashboard_activity
from specivo.services.api_key_scope import acts_as_admin
from specivo.services.dashboard_service import DashboardScope, load_scope
from specivo.services.permission_service import clear_role_cache
from tests.factories.issue import IssueFactory
from tests.factories.project import ProjectFactory
from tests.services.test_ai_spend_reports import World, build_world

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

#: Ages of the journals written on each issue: inside 7 days, inside 90, older.
_AGES = (timedelta(hours=1), timedelta(days=3), timedelta(days=30), timedelta(days=200), timedelta(days=900))


@pytest_asyncio.fixture
async def w(db_session: AsyncSession) -> World:
    world = await build_world(db_session, "dw")
    clear_role_cache(db_session)
    return world


async def _journal(db: AsyncSession, *, age: timedelta, user: User, seq: int, **kw: object) -> Journal:
    journal = Journal(user_id=user.id, sequence=seq, created_at=utcnow() - age, notes=f"note {seq}", **kw)
    db.add(journal)
    await db.flush()
    return journal


async def _public_project(db: AsyncSession, w: World) -> Issue:
    """A public project ``DWPUB`` with one issue, so non-members have something to see."""
    project = ProjectFactory.build(key="DWPUB", identifier="dwpub", is_public=True)
    db.add(project)
    await db.flush()
    template = w.public_issue
    issue = IssueFactory.build(
        project_id=project.id,
        project_key=project.key,
        sequence_number=1,
        tracker_id=template.tracker_id,
        status_id=template.status_id,
        priority_id=template.priority_id,
        author_id=w.mgr.id,
        subject="Public project work",
    )
    db.add(issue)
    await db.flush()
    return issue


async def _seed(db: AsyncSession, w: World) -> None:
    """Journals of every kind, at every age: visible, private issue, private note, wiki edit, public project."""
    public_project_issue = await _public_project(db, w)
    wiki = Wiki(project_id=w.p.id)
    db.add(wiki)
    await db.flush()
    page = WikiPage(wiki_id=wiki.id, title="Runbook", slug="runbook")
    db.add(page)
    await db.flush()
    seq = 0
    for age in _AGES:
        for issue in (w.public_issue, w.private_issue, public_project_issue):
            seq += 1
            await _journal(db, age=age, user=w.mgr, seq=seq, issue_id=issue.id, project_id=issue.project_id)
        seq += 1
        await _journal(db, age=age, user=w.mgr, seq=seq, issue_id=w.public_issue.id, project_id=w.p.id, is_private=True)
        seq += 1
        await _journal(db, age=age, user=w.alice, seq=seq, wiki_page_id=page.id, project_id=w.p.id)
    await db.commit()


def _reference_stmt(scope: DashboardScope) -> object:
    """The feed as it was read before the windows: every reachable journal, ``issue_id IN (visible ids)``."""
    project_ids = sorted(scope.project_ids)
    visible = select(Issue.id).where(
        Issue.project_id.in_(project_ids), *([scope.issue_visibility] if scope.issue_visibility is not None else [])
    )
    stmt = (
        select(Journal.id)
        .join(User, User.id == Journal.user_id)
        .where(
            Journal.project_id.in_(project_ids),
            or_(
                Journal.issue_id.in_(visible),
                and_(Journal.wiki_page_id.is_not(None), Journal.project_id.in_(sorted(scope.wiki_project_ids) or [0])),
            ),
        )
        .order_by(Journal.created_at.desc(), Journal.id.desc())
        .limit(dashboard_activity.ACTIVITY_SOURCE_LIMIT)
    )
    if not acts_as_admin(scope.user):
        stmt = stmt.where(Journal.is_private.is_(False))
    return stmt


async def _feed_ids(db: AsyncSession, scope: DashboardScope) -> list[int]:
    stmt = dashboard_activity._journal_feed_stmt(scope, "all", None)
    return [j.id for j in await dashboard_activity._newest_journals(db, stmt)]


@pytest.mark.parametrize("page", [2, 4, 7, 12, 60])
async def test_windows_return_exactly_the_unwindowed_feed_for_every_viewer(
    db_session: AsyncSession, w: World, monkeypatch: pytest.MonkeyPatch, page: int
) -> None:
    await _seed(db_session, w)
    monkeypatch.setattr(dashboard_activity, "ACTIVITY_SOURCE_LIMIT", page)
    seen_any = False
    for name in ("admin", "mgr", "alice", "carol", "dave"):
        user = getattr(w, name)
        clear_role_cache(db_session)
        scope = await load_scope(db_session, user)
        expected = list((await db_session.execute(_reference_stmt(scope))).scalars())  # type: ignore[call-overload]
        assert await _feed_ids(db_session, scope) == expected, name
        seen_any = seen_any or bool(expected)
    assert seen_any


async def test_old_journals_are_found_when_the_recent_windows_are_short(
    db_session: AsyncSession, w: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With a page larger than the 7- and 90-day windows hold, the feed reaches back years."""
    await _seed(db_session, w)
    monkeypatch.setattr(dashboard_activity, "ACTIVITY_SOURCE_LIMIT", 1000)
    scope = await load_scope(db_session, w.admin)
    journals = await dashboard_activity._newest_journals(
        db_session, dashboard_activity._journal_feed_stmt(scope, "all", None)
    )
    oldest = min(j.created_at for j in journals)
    assert utcnow() - oldest > timedelta(days=800)
    assert [j.created_at for j in journals] == sorted((j.created_at for j in journals), reverse=True)


async def test_private_issues_and_notes_stay_hidden_from_a_member_who_sees_own_issues(
    db_session: AsyncSession, w: World
) -> None:
    await _seed(db_session, w)
    scope = await load_scope(db_session, w.alice)
    journals = await dashboard_activity._newest_journals(
        db_session, dashboard_activity._journal_feed_stmt(scope, "all", None)
    )
    assert journals
    assert all(not j.is_private for j in journals)
    assert w.private_issue.id not in {j.issue_id for j in journals}


async def test_a_project_set_past_the_bind_parameter_limit_reads_the_feed(db_session: AsyncSession, w: World) -> None:
    """33,000 project ids that do not exist plus the real ones: one array parameter, the real journals come back."""
    await _seed(db_session, w)
    scope = await load_scope(db_session, w.admin)
    real = set(scope.project_ids)
    fake = set(range(1_500_000_000, 1_500_033_000))
    wide = DashboardScope(
        user=scope.user,
        projects=scope.projects,
        project_ids=real | fake,
        wiki_project_ids=set(scope.wiki_project_ids) | fake,
        issue_visibility=scope.issue_visibility,
    )
    ids = await _feed_ids(db_session, wide)
    assert ids == await _feed_ids(db_session, scope)
    assert ids
    assert await dashboard_activity.activity_groups(db_session, wide)
