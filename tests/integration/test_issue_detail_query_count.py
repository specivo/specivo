"""How many SQL statements the issue page and its lazily loaded tabs run.

The page used to run one query per widget and the Development section twice
(summary and timeline), which made a small issue cost over fifty round trips.
These tests count the statements of one request with the shared
``recorded_statements`` helper and pin two things:

* the first page load stays under a fixed bound, with and without
  development data, because tab contents load only when the tab is opened;
* the count does not grow with the number of journals, watchers, relations,
  tags, time entries or development items (no N+1).

Each lazily loaded tab partial gets the same treatment.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy.dialects.postgresql import Range
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.ai_usage_entry import AiUsageEntry
from specivo.models.issue import Issue
from specivo.models.journal import Journal, JournalDetail
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule
from specivo.models.relation import IssueRelation
from specivo.models.repository import (
    CiRun,
    Deployment,
    IssueCommitLink,
    IssuePullRequestLink,
    PullRequest,
    PullRequestReview,
    RepositoryCommit,
)
from specivo.models.role import Role
from specivo.models.tag import Tag, TagLink
from specivo.models.watcher import Watcher
from specivo.testing.sql_recorder import recorded_statements
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.notification import NotificationFactory
from tests.factories.project import ProjectFactory
from tests.factories.time_entry import TimeEntryActivityFactory, TimeEntryFactory
from tests.factories.user import TEST_PASSWORD, UserFactory
from tests.fixtures.forge_hooks import make_integration

pytestmark = [
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.integration,
    pytest.mark.usefixtures("pinned_lookup_cache"),
]

# The first page load, whatever the issue holds. Loading the issue reads its project's issue tracking
# module once (the module switch binds every issue read); the answer is kept for the rest of the request.
PAGE_QUERY_BUDGET = 26
# One lazily loaded tab partial (the module read included).
TAB_QUERY_BUDGET = 13
# The mentions tab reads the projects whose wiki the reader may read once more (two queries), so its
# link reads leave out pages and notes the reader may not see before their cap, in SQL.
MENTIONS_TAB_QUERY_BUDGET = TAB_QUERY_BUDGET + 2
# The mentions tab with every section filled (text links, comments, typed links both ways, concept
# mentions): each kind of row costs a fixed few queries (visibility, description, provenance), none per row.
# The sections share the session's memberships and module answers, so each is read once per request
# (each module once, issue tracking included), and no section reads the anonymous switch for a member.
LINKED_MENTIONS_QUERY_BUDGET = 37

NOW = datetime.now(UTC)
REPO_URL = "https://forge.example.com/example-org/gadgets"
MEMBER_LOGIN = "qcount_member"
OUTSIDER_LOGIN = "qcount_outsider"


@dataclass
class World:
    project: object
    issues: list
    member: object
    others: list
    tracker: object
    status: object
    priority: object
    activity: object
    integration: object


@pytest_asyncio.fixture
async def world(db_session: AsyncSession) -> World:
    """A private project, a member with every permission (not an admin), people to watch and log time."""
    tracker, status, priority = TrackerFactory.build(), StatusFactory.build(), PriorityFactory.build()
    activity = TimeEntryActivityFactory.build()
    project = ProjectFactory.build(key="QCNT", identifier="qcnt", name="Query count", is_public=False)
    member = UserFactory.build(login=MEMBER_LOGIN, status="active")
    outsider = UserFactory.build(login=OUTSIDER_LOGIN, status="active")
    others = [UserFactory.build(login=f"qcount_user{n}", status="active") for n in range(10)]
    db_session.add_all([tracker, status, priority, activity, project, member, outsider, *others])
    await db_session.flush()
    for module in ("issue_tracking", "time_tracking"):
        db_session.add(EnabledModule(project_id=project.id, name=module))
    role = Role(name="qcount-manager", permissions=["*"], builtin=0, issues_visibility="all")
    db_session.add(role)
    await db_session.flush()
    for person in (member, *others):
        m = Member(user_id=person.id, project_id=project.id)
        db_session.add(m)
        await db_session.flush()
        db_session.add(MemberRole(member_id=m.id, role_id=role.id))
    issues = []
    for n in range(1, 25):
        issue = IssueFactory.build(
            project_id=project.id,
            project_key=project.key,
            sequence_number=n,
            tracker_id=tracker.id,
            status_id=status.id,
            priority_id=priority.id,
            author_id=member.id,
            assigned_to_id=member.id,
            subject=f"Query count issue {n}",
            description=f"See QCNT-{n + 1} for the follow-up.",
        )
        db_session.add(issue)
        issues.append(issue)
    await db_session.flush()
    integration = await make_integration(db_session, project)
    integration.repo_url = REPO_URL
    integration.repo_full_name = "example-org/gadgets"
    await db_session.commit()
    return World(project, issues, member, others, tracker, status, priority, activity, integration)


async def _fill(db: AsyncSession, w: World, issue, n: int) -> None:
    """Give *issue* n journals (with field changes), watchers, relations, tags and time entries."""
    for i in range(n):
        author = w.others[i % len(w.others)]
        journal = Journal(
            issue_id=issue.id, project_id=w.project.id, user_id=author.id, notes=f"Comment {i}", sequence=i + 1
        )
        db.add(journal)
        await db.flush()
        db.add(
            JournalDetail(
                journal_id=journal.id,
                property="attr",
                prop_key="assigned_to_id",
                old_value=str(w.member.id),
                new_value=str(author.id),
            )
        )
        if i < len(w.others):
            db.add(Watcher(issue_id=issue.id, user_id=author.id))
            db.add(IssueRelation(issue_from_id=issue.id, issue_to_id=w.issues[20 - i].id, relation_type="relates"))
        tag = Tag(project_id=w.project.id, name=f"qtag-{issue.id}-{i}", color="#336699")
        db.add(tag)
        await db.flush()
        db.add(TagLink(tag_id=tag.id, issue_id=issue.id))
        db.add(
            TimeEntryFactory.build(
                project_id=w.project.id,
                issue_id=issue.id,
                user_id=author.id,
                activity_id=w.activity.id,
                hours=Decimal("1.50"),
            )
        )
    await db.commit()


async def _develop(db: AsyncSession, w: World, issue, n: int) -> None:
    """Link n commits (each with a build and a deployment) and n pull requests (each reviewed) to *issue*."""
    for i in range(n):
        sha = f"{issue.id:04x}{i:04x}".ljust(40, "c")
        commit = RepositoryCommit(
            integration_id=w.integration.id,
            sha=sha,
            message=f"Work on {issue.display_key} part {i}",
            url=f"{REPO_URL}/commit/{sha}",
            author_name="Alex Example",
            author_email="alex@example.com",
            committed_at=NOW - timedelta(days=3, minutes=i),
            branch="feat/gadgets",
        )
        pr = PullRequest(
            integration_id=w.integration.id,
            provider=w.integration.provider,
            number=1000 * issue.id + i,
            title=f"Gadgets part {i}",
            url=f"{REPO_URL}/pull/{i}",
            state="open",
            source_branch="feat/gadgets",
            target_branch="main",
            author_login="alex-example",
            provider_updated_at=NOW - timedelta(days=2, minutes=i),
        )
        db.add_all([commit, pr])
        await db.flush()
        db.add(IssueCommitLink(commit_id=commit.id, issue_id=issue.id, source="message", keyword="refs"))
        db.add(IssuePullRequestLink(pull_request_id=pr.id, issue_id=issue.id, source="body", closing=i == 0))
        db.add(
            PullRequestReview(
                pull_request_id=pr.id,
                reviewer_login="sam-example",
                state="approved",
                url=f"{REPO_URL}/pull/{i}#review",
                submitted_at=NOW - timedelta(days=1, minutes=i),
            )
        )
        db.add(
            CiRun(
                integration_id=w.integration.id,
                provider="github",
                run_type="workflow_run",
                external_id=100_000 * issue.id + i,
                name="Tests",
                status="success",
                head_sha=sha,
                branch="feat/gadgets",
                url=f"{REPO_URL}/actions/runs/{i}",
                attempt=1,
                occurred_at=NOW - timedelta(hours=20, minutes=i),
            )
        )
        db.add(
            Deployment(
                integration_id=w.integration.id,
                provider="github",
                external_id=100_000 * issue.id + i,
                environment="production" if i % 2 == 0 else "staging",
                status="success",
                sha=sha,
                ref="main",
                url=f"{REPO_URL}/deployments/{i}",
                deployed_at=NOW - timedelta(hours=2, minutes=i),
                occurred_at=NOW - timedelta(hours=2, minutes=i),
            )
        )
    await db.commit()


async def _cookies(client: AsyncClient, login: str) -> dict[str, str]:
    resp = await client.post("/api/v1/auth/login/", json={"login": login, "password": TEST_PASSWORD})
    assert resp.status_code == 200, resp.text
    return {"access_token": resp.json()["access_token"]}


@dataclass
class Counted:
    status: int
    text: str
    statements: list[str]
    ms: float

    @property
    def count(self) -> int:
        return len(self.statements)


async def _counted_get(
    client: AsyncClient, db: AsyncSession, url: str, cookies: dict[str, str], headers: dict | None = None
) -> Counted:
    """GET *url* and record every SQL statement the request ran, after one warm-up request.

    The warm-up fills the process-wide caches (lookups, the notification
    badge; ``_pinned_lookup_cache`` keeps the lookups from expiring) the way
    any earlier request on a running server would, so the
    count is the steady state a reader sees. Each request gets its own
    session, as on a server, so nothing is carried over in an identity map.
    """
    await client.get(url, cookies=cookies, headers=headers)
    start = time.perf_counter()
    # The recorder leaves out the savepoints the test harness wraps each request in; a server has none.
    with recorded_statements(db) as statements:
        resp = await client.get(url, cookies=cookies, headers=headers)
    elapsed = (time.perf_counter() - start) * 1000
    return Counted(resp.status_code, resp.text, statements, elapsed)


def _explain(counted: Counted) -> str:
    return f"{counted.count} queries:\n" + "\n---\n".join(s[:400] for s in counted.statements)


# ---------------------------------------------------------------------------
# The first page load
# ---------------------------------------------------------------------------


async def test_page_without_development_stays_within_budget(client: AsyncClient, db_session: AsyncSession, world):
    issue = world.issues[0]
    await _fill(db_session, world, issue, 11)
    page = await _counted_get(client, db_session, f"/issue/{issue.display_key}/", await _cookies(client, MEMBER_LOGIN))
    assert page.status == 200, page.text
    assert page.count <= PAGE_QUERY_BUDGET, _explain(page)


async def test_page_with_development_stays_within_budget(client: AsyncClient, db_session: AsyncSession, world):
    """With development data, and with an unread notification (on another issue), so the page marks read too."""
    issue = world.issues[0]
    await _fill(db_session, world, issue, 11)
    await _develop(db_session, world, issue, 3)
    db_session.add(
        NotificationFactory.build(
            user_id=world.member.id,
            project_id=world.project.id,
            issue_id=world.issues[5].id,
            actor_id=world.others[0].id,
        )
    )
    await db_session.commit()
    page = await _counted_get(client, db_session, f"/issue/{issue.display_key}/", await _cookies(client, MEMBER_LOGIN))
    assert page.status == 200, page.text
    assert 'data-testid="development-tab"' in page.text
    assert page.count <= PAGE_QUERY_BUDGET, _explain(page)


async def test_page_count_does_not_grow_with_the_issue(client: AsyncClient, db_session: AsyncSession, world):
    """Journals, watchers, relations, tags, time entries and development items are not loaded one by one."""
    small, large = world.issues[0], world.issues[1]
    await _fill(db_session, world, small, 2)
    await _develop(db_session, world, small, 1)
    await _fill(db_session, world, large, 9)
    await _develop(db_session, world, large, 6)
    cookies = await _cookies(client, MEMBER_LOGIN)
    few = await _counted_get(client, db_session, f"/issue/{small.display_key}/", cookies)
    many = await _counted_get(client, db_session, f"/issue/{large.display_key}/", cookies)
    assert few.status == many.status == 200
    assert many.count == few.count, f"few: {_explain(few)}\n\nmany: {_explain(many)}"


async def test_page_count_does_not_depend_on_development_data(client: AsyncClient, db_session: AsyncSession, world):
    """The Development tab costs the page one cheap count, whether or not anything is linked."""
    plain, developed = world.issues[0], world.issues[1]
    await _fill(db_session, world, plain, 3)
    await _fill(db_session, world, developed, 3)
    await _develop(db_session, world, developed, 4)
    cookies = await _cookies(client, MEMBER_LOGIN)
    without = await _counted_get(client, db_session, f"/issue/{plain.display_key}/", cookies)
    with_dev = await _counted_get(client, db_session, f"/issue/{developed.display_key}/", cookies)
    assert with_dev.count == without.count, f"without: {_explain(without)}\n\nwith: {_explain(with_dev)}"


# ---------------------------------------------------------------------------
# The tabs loaded when opened
# ---------------------------------------------------------------------------

#: Every partial the issue page loads lazily: its tabs and the Relations tab's extras.
TAB_PARTIALS = (
    "development/",
    "development/timeline/",
    "time/",
    "agent-time/",
    "ai-usage/",
    "agents/",
    "attachments/",
    "activity/",
    "mentions/",
    "suggestions/",
)


@pytest.mark.parametrize("partial", TAB_PARTIALS)
async def test_tab_partial_stays_within_budget(client: AsyncClient, db_session: AsyncSession, world, partial: str):
    issue = world.issues[0]
    await _fill(db_session, world, issue, 6)
    await _develop(db_session, world, issue, 3)
    tab = await _counted_get(
        client,
        db_session,
        f"/partials/issues/{issue.display_key}/{partial}",
        await _cookies(client, MEMBER_LOGIN),
        headers={"HX-Request": "true"},
    )
    assert tab.status == 200, tab.text
    budget = MENTIONS_TAB_QUERY_BUDGET if partial == "mentions/" else TAB_QUERY_BUDGET
    assert tab.count <= budget, _explain(tab)


@pytest.mark.parametrize("partial", TAB_PARTIALS)
async def test_tab_partial_count_does_not_grow_with_the_issue(
    client: AsyncClient, db_session: AsyncSession, world, partial: str
):
    small, large = world.issues[0], world.issues[1]
    await _fill(db_session, world, small, 2)
    await _develop(db_session, world, small, 1)
    await _fill(db_session, world, large, 9)
    await _develop(db_session, world, large, 6)
    cookies = await _cookies(client, MEMBER_LOGIN)
    headers = {"HX-Request": "true"}
    few = await _counted_get(client, db_session, f"/partials/issues/{small.display_key}/{partial}", cookies, headers)
    many = await _counted_get(client, db_session, f"/partials/issues/{large.display_key}/{partial}", cookies, headers)
    assert few.status == many.status == 200
    assert many.count == few.count, f"few: {_explain(few)}\n\nmany: {_explain(many)}"


async def _link(db: AsyncSession, w: World, issue: Issue, sources: list[Issue]) -> None:
    """Point every issue of *sources* at *issue* in its text and a comment, and pair each with two wiki pages.

    One page mentions *issue* in its text and holds a typed link to it, the
    other is the target of a typed link from *issue*; *issue* also gets one
    concept mention per source. Each kind has as many rows as *sources*.
    """
    from specivo.services.entity_link_service import EntityLinkService
    from specivo.services.journal_service import JournalService
    from specivo.services.typed_link_service import add_typed_link
    from specivo.services.wiki_service import WikiService
    from tests.integration.link_review_helpers import mention

    keys: list[tuple[str, int]] = []
    for n, source in enumerate(sources):
        source.description = f"Depends on {issue.display_key}."
        keys.append(("issue", source.id))
        journal = await JournalService().add_comment(db, source, w.member, f"Blocked by {issue.display_key}.")
        keys.append(("journal", journal.id))
        spec, _content = await WikiService().create_page(
            db, w.project.id, f"Spec {issue.id} {n}", f"Specifies {issue.display_key}.", w.member
        )
        notes, _content = await WikiService().create_page(
            db, w.project.id, f"Notes {issue.id} {n}", "Background reading.", w.member
        )
        keys.append(("wiki_page", spec.id))
        await add_typed_link(db, w.member, ("wiki_page", spec.id), ("issue", issue.id), "documents")
        await add_typed_link(db, w.member, ("issue", issue.id), ("wiki_page", notes.id), "see_also")
        await db.commit()
        await mention(db, issue, f"Gadget part {issue.id}-{n}")
    assert await EntityLinkService().rebuild_sources(db, keys) == []
    await db.commit()


async def test_mentions_partial_count_does_not_grow_with_links(client: AsyncClient, db_session: AsyncSession, world):
    """Text links, comments, typed links both ways and concept mentions are read in batches, not one by one."""
    from specivo.services.concept_extraction import ENABLED_SETTING

    db_session.add(EnabledModule(project_id=world.project.id, name="wiki"))
    world.project.settings = {**(world.project.settings or {}), ENABLED_SETTING: True}
    await db_session.commit()
    small, large = world.issues[0], world.issues[1]
    await _link(db_session, world, small, world.issues[10:11])
    await _link(db_session, world, large, world.issues[12:18])
    cookies = await _cookies(client, MEMBER_LOGIN)
    headers = {"HX-Request": "true"}
    few = await _counted_get(client, db_session, f"/partials/issues/{small.display_key}/mentions/", cookies, headers)
    many = await _counted_get(client, db_session, f"/partials/issues/{large.display_key}/mentions/", cookies, headers)
    assert few.status == many.status == 200
    # Every row is there: six of each, so a query per row would show.
    for n in range(6):
        assert f"Spec {large.id} {n}" in many.text
        assert f"Notes {large.id} {n}" in many.text
        assert f"Gadget part {large.id}-{n}" in many.text
        assert world.issues[12 + n].display_key in many.text
    assert many.count == few.count, f"few: {_explain(few)}\n\nmany: {_explain(many)}"
    assert many.count <= LINKED_MENTIONS_QUERY_BUDGET, _explain(many)


@pytest.mark.parametrize("partial", TAB_PARTIALS)
async def test_tab_partial_refuses_an_outsider(client: AsyncClient, db_session: AsyncSession, world, partial: str):
    """A signed-in user who may not see the issue gets 404 from every partial, as from the page."""
    issue = world.issues[0]
    await _develop(db_session, world, issue, 1)
    cookies = await _cookies(client, OUTSIDER_LOGIN)
    page = await client.get(f"/issue/{issue.display_key}/", cookies=cookies)
    assert page.status_code == 404
    resp = await client.get(
        f"/partials/issues/{issue.display_key}/{partial}", cookies=cookies, headers={"HX-Request": "true"}
    )
    assert resp.status_code == 404, resp.text


async def _usage(db: AsyncSession, w: World, issue, n: int) -> None:
    """Give *issue* n AI usage entries of the member with measured time, overlapping, in n client sessions."""
    start = datetime(2026, 3, 5, 9, tzinfo=UTC)
    for i in range(n):
        db.add(
            AiUsageEntry(
                project_id=w.project.id,
                issue_id=issue.id,
                user_id=w.member.id,
                reporter_user_id=w.member.id,
                source="manual",
                attribution_method="explicit",
                tool_slug="claude-code",
                provider="testlab",
                model="lab-model-1",
                usage_date=start.date(),
                input=100,
                cost_type="api",
                priced_at=start,
                external_session_id=f"qcount-{issue.id}-{i}",
                active_seconds=1800,
                active_spans=[
                    Range(start + timedelta(minutes=10 * i), start + timedelta(minutes=10 * i + 30), bounds="[)")
                ],
                active_time_version=1,
            )
        )
    await db.commit()


async def test_agent_time_partial_count_does_not_grow_with_usage_or_sub_issues(
    client: AsyncClient, db_session: AsyncSession, world
):
    """The agent time block reads sums and the union in SQL: no query per entry, session or sub-issue."""
    small, large = world.issues[0], world.issues[1]
    for sub in world.issues[2:5]:
        sub.parent_id = large.id
    await db_session.commit()
    await _usage(db_session, world, small, 1)
    await _usage(db_session, world, large, 6)
    for sub in world.issues[2:5]:
        await _usage(db_session, world, sub, 2)
    cookies = await _cookies(client, MEMBER_LOGIN)
    headers = {"HX-Request": "true"}
    few = await _counted_get(client, db_session, f"/partials/issues/{small.display_key}/agent-time/", cookies, headers)
    many = await _counted_get(client, db_session, f"/partials/issues/{large.display_key}/agent-time/", cookies, headers)
    assert few.status == many.status == 200
    assert 'data-testid="agent-time-wall"' in many.text
    assert many.count == few.count, f"few: {_explain(few)}\n\nmany: {_explain(many)}"
    assert many.count <= TAB_QUERY_BUDGET, _explain(many)


async def test_time_partial_needs_view_time_entries(client: AsyncClient, db_session: AsyncSession, world):
    """A member who may only log time gets the form on the page, but no list: the partial is 404 for them."""
    issue = world.issues[0]
    logger = UserFactory.build(login="qcount_logger", status="active")
    db_session.add(logger)
    await db_session.flush()
    role = Role(name="qcount-logger", permissions=["view_issues", "log_time"], builtin=0, issues_visibility="all")
    db_session.add(role)
    await db_session.flush()
    member = Member(user_id=logger.id, project_id=world.project.id)
    db_session.add(member)
    await db_session.flush()
    db_session.add(MemberRole(member_id=member.id, role_id=role.id))
    await _fill(db_session, world, issue, 2)
    cookies = await _cookies(client, "qcount_logger")
    page = await client.get(f"/issue/{issue.display_key}/", cookies=cookies)
    assert page.status_code == 200
    assert 'data-tab="time"' in page.text
    assert 'data-testid="time-tab-entries"' not in page.text
    resp = await client.get(f"/partials/issues/{issue.display_key}/time/", cookies=cookies)
    assert resp.status_code == 404


async def test_time_partial_lists_the_entries(client: AsyncClient, db_session: AsyncSession, world):
    issue = world.issues[0]
    await _fill(db_session, world, issue, 3)
    cookies = await _cookies(client, MEMBER_LOGIN)
    page = await client.get(f"/issue/{issue.display_key}/", cookies=cookies)
    # The page shows the count and the hours, not the entries.
    time_tab = r'data-tab="time"[^>]*><span id="issue-tab-time-label">[^<]*</span> <span class="tab-count">3</span>'
    assert re.search(time_tab, page.text)
    assert "4.5h" in page.text or "4.5" in page.text
    assert 'data-testid="time-tab-table"' not in page.text
    resp = await client.get(f"/partials/issues/{issue.display_key}/time/", cookies=cookies)
    assert resp.status_code == 200
    assert 'data-testid="time-tab-table"' in resp.text
    assert resp.text.count("<tr>") == 1 + 3 + 1  # head, three entries, total
    assert "4.50h" in resp.text


async def test_development_tab_is_counted_not_loaded(client: AsyncClient, db_session: AsyncSession, world):
    issue = world.issues[0]
    await _develop(db_session, world, issue, 2)
    page = await client.get(f"/issue/{issue.display_key}/", cookies=await _cookies(client, MEMBER_LOGIN))
    assert re.search(r'id="development-tab-count">4</span>', page.text)
    assert 'data-testid="development-panel"' not in page.text
    assert 'hx-trigger="sp-show-tab-development from:body once, sp-dev-refresh"' in page.text
