"""The notifications page (/my/notifications/) and the pieces it adds to the API.

Covers:
- every combination of the state tab, the kind chips and the project filter
  renders the right rows, marks the active tab and chips, and links every
  other combination (the page works without JavaScript);
- the project field's text (``project``) is read as a key without
  JavaScript; an unseen project is a 404, an unknown kind a 422;
- items are grouped by day in the reader's timezone (``Asia/Bangkok``)
  and language, on the page and in the list fragment;
- the full item: kind pill with its label, status changes with badges, the
  per-state controls, the generic sentence without a link for an issue the
  reader can no longer see;
- ``GET /api/v1/notifications/counts/?project_key=`` and
  ``GET /api/v1/projects/?q=`` (the project filter's suggestions).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from html import unescape
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.models.issue import Issue
from specivo.models.member import Member, MemberRole
from specivo.models.notification import Notification, event_entry
from specivo.models.project import EnabledModule, Project
from specivo.models.role import Role
from specivo.models.user import User
from specivo.services.permission_service import clear_role_cache
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.notification import NotificationFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

PAGE = "/my/notifications/"
TEMPLATES = Path(__file__).resolve().parents[2] / "specivo" / "templates" / "themes" / "default" / "pages"
_ITEM = re.compile(r'<li class="(sp-notif-item [^"]*)"[^>]*?data-notif-id="(\d+)"')


@dataclass
class World:
    a: Project
    b: Project
    actor: User
    a_issues: list[Issue]
    b_issue: Issue
    status_new: int
    status_doing: int


async def _member(db: AsyncSession, user: User, project: Project) -> Member:
    role = Role(name=f"NPG-{project.key}-{user.id}", permissions=["view_issues"], builtin=0, issues_visibility="all")
    db.add(role)
    await db.flush()
    member = Member(user_id=user.id, project_id=project.id)
    db.add(member)
    await db.flush()
    db.add(MemberRole(member_id=member.id, role_id=role.id))
    await db.flush()
    return member


@pytest_asyncio.fixture
async def world(db_session: AsyncSession) -> World:
    db = db_session
    tracker, priority = TrackerFactory.build(), PriorityFactory.build()
    new, doing = StatusFactory.build(name="New"), StatusFactory.build(name="In Progress")
    a = ProjectFactory.build(key="NPGA", identifier="npga", name="Page Alpha", is_public=False)
    b = ProjectFactory.build(key="NPGB", identifier="npgb", name="Page Beta", is_public=False)
    actor = UserFactory.build(login="npg_actor", display_name="Maya Chen")
    db.add_all([tracker, priority, new, doing, a, b, actor])
    await db.flush()
    db.add_all([EnabledModule(project_id=p.id, name="issue_tracking") for p in (a, b)])

    def issue(project: Project, n: int, subject: str) -> Issue:
        return IssueFactory.build(
            project_id=project.id,
            project_key=project.key,
            sequence_number=n,
            tracker_id=tracker.id,
            status_id=doing.id,
            priority_id=priority.id,
            author_id=actor.id,
            subject=subject,
        )

    a_issues = [issue(a, n, f"Alpha page task {n}") for n in range(1, 4)]
    b_issue = issue(b, 1, "Beta page task")
    db.add_all([*a_issues, b_issue])
    await _member(db, actor, a)
    await _member(db, actor, b)
    await db.commit()
    return World(a, b, actor, a_issues, b_issue, new.id, doing.id)


@pytest_asyncio.fixture
async def reader(auth_client: AsyncClient, db_session: AsyncSession, world: World) -> User:
    """The signed-in user of ``auth_client``, a member of both projects."""
    user = auth_client.state.user
    await _member(db_session, user, world.a)
    await _member(db_session, user, world.b)
    await db_session.commit()
    clear_role_cache(db_session)
    return user


async def _row(
    db: AsyncSession,
    user: User,
    issue: Issue,
    *,
    kind: str = "comment",
    at: datetime | None = None,
    minutes_ago: int = 0,
    read: bool = False,
    done: bool = False,
    actor: User | None = None,
    reason: str = "watching",
    changes: list[dict] | None = None,
) -> Notification:
    when = at or utcnow() - timedelta(minutes=minutes_ago)
    row = NotificationFactory.build(
        user_id=user.id,
        kind=kind,
        reason=reason,
        project_id=issue.project_id,
        issue_id=issue.id,
        actor_id=actor.id if actor else None,
        last_event_at=when,
        read_at=when if read or done else None,
        done_at=when if done else None,
    )
    if changes:
        row.data = {
            "events": [event_entry(journal_id=None, actor_id=row.actor_id, at=when, changes=changes)],
            "actor_ids": [row.actor_id] if row.actor_id else [],
        }
    db.add(row)
    await db.flush()
    return row


def _items(html: str) -> list[tuple[int, str]]:
    return [(int(i), cls) for cls, i in _ITEM.findall(html)]


def _block(html: str, notification_id: int) -> str:
    """The markup of one item."""
    match = re.search(
        rf'<li class="sp-notif-item [^"]*"[^>]*data-notif-id="{notification_id}".*?</div>\s*</li>', html, re.S
    )
    assert match, notification_id
    return match.group(0)


def _ids(html: str) -> list[int]:
    return [i for i, _ in _items(html)]


def _hrefs(html: str, marker: str) -> list[str]:
    return [unescape(h) for h in re.findall(rf'<a[^>]*{marker}[^>]*href="([^"]+)"', html)] + [
        unescape(h) for h in re.findall(rf'<a[^>]*href="([^"]+)"[^>]*{marker}', html)
    ]


# ---------------------------------------------------------------------------
# Filters
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture
async def rows(db_session: AsyncSession, world: World, reader: User) -> dict[str, Notification]:
    a1, a2, a3 = world.a_issues
    made = {
        "a_comment": await _row(db_session, reader, a1, kind="comment", minutes_ago=1, actor=world.actor),
        "a_mention_read": await _row(
            db_session, reader, a2, kind="mention", minutes_ago=2, read=True, reason="mentioned"
        ),
        "a_status_done": await _row(db_session, reader, a3, kind="status_change", minutes_ago=3, done=True),
        "b_comment": await _row(db_session, reader, world.b_issue, kind="comment", minutes_ago=4),
        "b_assignment": await _row(
            db_session, reader, world.b_issue, kind="assignment", minutes_ago=5, reason="assigned"
        ),
    }
    await db_session.commit()
    return made


STATES = {
    "inbox": {"a_comment", "a_mention_read", "b_comment", "b_assignment"},
    "unread": {"a_comment", "b_comment", "b_assignment"},
    "done": {"a_status_done"},
}
KIND_SETS = {"": set(), "comment": {"comment"}, "comment+mention": {"comment", "mention"}}
PROJECTS = {"": None, "NPGA": "NPGA", "npgb": "NPGB"}


@pytest.mark.parametrize("project", list(PROJECTS))
@pytest.mark.parametrize("kinds", list(KIND_SETS))
@pytest.mark.parametrize("state", list(STATES))
async def test_every_filter_combination(
    auth_client: AsyncClient, rows: dict[str, Notification], state: str, kinds: str, project: str
) -> None:
    kind_list = kinds.split("+") if kinds else []
    params: list[tuple[str, str]] = [("state", state), *(("kind", k) for k in kind_list)]
    if project:
        params.append(("project_key", project))
    resp = await auth_client.get(PAGE, params=params)
    assert resp.status_code == 200, resp.text
    html = resp.text

    expected = {
        rows[name].id
        for name in STATES[state]
        if (not kind_list or rows[name].kind in kind_list)
        and (not project or name.startswith("a_" if PROJECTS[project] == "NPGA" else "b_"))
    }
    assert set(_ids(html)) == expected

    # The active tab, the active chips and the hidden inputs carry the view.
    assert re.search(rf'data-notif-tab="{state}" aria-current="page"', html)
    assert len(re.findall(r'aria-current="page"', html)) == 1
    for k in ("mention", "assignment", "comment", "status_change", "issue_change", "new_issue", "conversation"):
        active = re.search(rf'data-notif-chip="{k}" aria-current="true"', html) is not None
        assert active == (k in kind_list), k
    for k in kind_list:
        assert f'<input type="hidden" name="kind" value="{k}">' in html
    if project:
        assert f'<input type="hidden" name="project_key" value="{PROJECTS[project]}">' in html  # the chip
        assert "Page Alpha" in html if PROJECTS[project] == "NPGA" else "Page Beta" in html

    # Every chip toggles its kind and keeps the state and the project; no link carries a cursor.
    chip_hrefs = re.findall(r'href="([^"]+)" data-notif-chip="(\w+)"', html)
    assert len(chip_hrefs) == 7
    for href, k in chip_hrefs:
        href = unescape(href)
        assert ("kind=" + k in href) == (k not in kind_list), (k, href)
        assert ("state=" + state in href) == (state != "inbox")
        if project:
            assert "project_key=" + PROJECTS[project] in href
        assert "cursor=" not in href
    if not expected:
        assert "sp-notif-empty-page" in html


async def test_no_javascript_paths(
    auth_client: AsyncClient, db_session: AsyncSession, world: World, reader: User
) -> None:
    made = [
        await _row(db_session, reader, world.a_issues[n % 3], kind="comment", minutes_ago=n, actor=world.actor)
        for n in range(3)
    ]
    await _row(db_session, reader, world.b_issue, kind="comment", minutes_ago=4)
    await db_session.commit()

    # The project field's text, submitted without picking a suggestion, is a key (any case).
    resp = await auth_client.get(PAGE, params={"project": "npga", "per_page": 2})
    assert resp.status_code == 200, resp.text
    html = resp.text
    assert _ids(html) == [made[0].id, made[1].id]
    assert '<noscript><button type="submit"' in html
    assert 'action="/my/notifications/"' in html and 'method="get"' in html

    # "Load more" is a plain link to the next page of the same view.
    more = unescape(re.search(r'class="sp-btn sp-btn-ghost sp-notif-load-more" href="([^"]+)"', html).group(1))
    assert more.startswith("/my/notifications/?state=inbox&project_key=NPGA&per_page=2&cursor=")
    rest = await auth_client.get(more)
    assert rest.status_code == 200 and _ids(rest.text) == [made[2].id]
    assert "Back to the newest" in rest.text and "sp-notif-load-more" not in rest.text
    assert 'data-paged="true"' in rest.text

    # The tabs keep the project; the chip's clear link drops it.
    tabs = dict((s, unescape(h)) for h, s in re.findall(r'href="([^"]+)" data-notif-tab="(\w+)"', html))
    assert tabs == {
        "inbox": "/my/notifications/?project_key=NPGA",
        "unread": "/my/notifications/?state=unread&project_key=NPGA",
        "done": "/my/notifications/?state=done&project_key=NPGA",
    }
    assert 'href="/my/notifications/" class="sp-filter-chip-clear"' in html

    # The settings link and the controls that need JavaScript (hidden by CSS until it runs).
    assert 'href="/my/preferences/#notifications"' in html
    assert "sp-notif-needs-js" in html and 'x-data="notificationInbox"' in html
    for name in ("notifications.html", "notifications/_list.html", "notifications/_item.html"):
        source = (TEMPLATES / name).read_text(encoding="utf-8").lower()
        assert "<script" not in source and "style=" not in source, name


async def test_unknown_values_and_unseen_projects(auth_client: AsyncClient, reader: User) -> None:
    assert (await auth_client.get(PAGE, params={"kind": "reaction"})).status_code == 422
    assert (await auth_client.get(PAGE, params={"state": "bogus"})).status_code == 422
    # project_key, the canonical parameter, stays strict.
    assert (await auth_client.get(PAGE, params={"project_key": "NOPE"})).status_code == 404
    assert (await auth_client.get(PAGE, params={"project_key": "K" * 51})).status_code == 422
    assert (await auth_client.get(PAGE, params={"project_key": "NPGB"})).status_code == 200


@pytest.mark.parametrize("typed", ["NOPE", "Page Alpha", "NPG", "x" * 120], ids=["key", "name", "partial", "long"])
async def test_typed_project_text_that_matches_nothing_shows_no_match(
    auth_client: AsyncClient, rows: dict[str, Notification], typed: str
) -> None:
    """The project field's text without JavaScript: no 404 or 422, an empty list, the text kept."""
    resp = await auth_client.get(PAGE, params={"project": typed, "kind": "comment"})
    assert resp.status_code == 200, resp.text
    html = resp.text
    assert _ids(html) == []
    assert "No notifications match these filters." in html
    assert "No project matches this text." in html
    assert f'value="{typed}"' in html and 'aria-describedby="sp-notif-project-nomatch"' in html
    # Nothing to count and no live comparison or "Mark all read" on an empty view.
    assert 'data-counts-url=""' in html and 'data-paged="true"' in html
    assert "sp-notif-inbox-mark-all" not in html
    assert re.search(r'data-notif-kind-count="comment" hidden', html)
    assert '<input type="hidden" name="kind" value="comment">' in html
    # The other filters' links drop the text.
    chip = unescape(re.search(r'href="([^"]+)" data-notif-chip="mention"', html).group(1))
    assert "project" not in chip

    # A typed text that is a key still filters, and the canonical key wins over the text.
    match = await auth_client.get(PAGE, params={"project": "npgb", "kind": "comment"})
    assert _ids(match.text) == [rows["b_comment"].id]
    both = await auth_client.get(PAGE, params={"project_key": "NPGA", "project": typed, "kind": "comment"})
    assert both.status_code == 200 and _ids(both.text) == [rows["a_comment"].id]


async def test_a_visitor_is_sent_to_the_login_page(client: AsyncClient) -> None:
    resp = await client.get(PAGE, follow_redirects=False)
    assert resp.status_code == 302 and resp.headers["location"].startswith("/login/")


async def test_counts_by_kind_and_unread_tab(
    auth_client: AsyncClient, rows: dict[str, Notification], world: World
) -> None:
    html = (await auth_client.get(PAGE)).text
    counts = dict(re.findall(r'data-notif-kind-count="(\w+)"[^>]*>.*?</span>(\d+)</span>', html))
    assert counts == {
        "mention": "0",
        "assignment": "1",
        "comment": "2",
        "status_change": "0",
        "issue_change": "0",
        "new_issue": "0",
        "conversation": "0",
    }
    assert re.search(r'data-notif-kind-count="mention" hidden', html)
    assert re.search(r"data-notif-unread-total><span[^>]*>: </span>3</span>", html)

    scoped = (await auth_client.get(PAGE, params={"project_key": "NPGA"})).text
    assert re.search(r"data-notif-unread-total><span[^>]*>: </span>1</span>", scoped)

    api = "/api/v1/notifications/counts/"
    assert (await auth_client.get(api)).json()["total"] == 3
    a = (await auth_client.get(api, params={"project_key": "npga"})).json()
    assert a["total"] == 1 and a["by_kind"]["comment"] == 1 and a["by_kind"]["assignment"] == 0
    b = (await auth_client.get(api, params={"project_key": "NPGB"})).json()
    assert b["total"] == 2 and b["by_kind"] == {**dict.fromkeys(b["by_kind"], 0), "comment": 1, "assignment": 1}
    assert (await auth_client.get(api, params={"project_key": "NOPE"})).status_code == 404


async def test_mark_all_read_for_a_filter_changes_only_that_filter(
    auth_client: AsyncClient, rows: dict[str, Notification], db_session: AsyncSession
) -> None:
    # The page's data-filter is what the component sends with state=unread.
    html = (await auth_client.get(PAGE, params={"kind": "comment", "project_key": "NPGB"})).text
    data_filter = unescape(re.search(r"data-filter='([^']*)'", html).group(1))
    assert data_filter == '{"kind": ["comment"], "project_key": "NPGB"}'
    resp = await auth_client.post(
        "/api/v1/notifications/bulk/",
        json={"action": "read", "filter": {**json.loads(data_filter), "state": "unread"}},
    )
    assert resp.status_code == 200 and resp.json()["updated"] == 1
    for name in ("b_comment", "a_comment", "b_assignment"):
        await db_session.refresh(rows[name])
    assert rows["b_comment"].read_at is not None
    assert rows["a_comment"].read_at is None and rows["b_assignment"].read_at is None


# ---------------------------------------------------------------------------
# Day groups
# ---------------------------------------------------------------------------


async def test_days_follow_the_reader_timezone(
    auth_client: AsyncClient, db_session: AsyncSession, world: World, reader: User
) -> None:
    reader.timezone = "Asia/Bangkok"
    await db_session.commit()
    bangkok = ZoneInfo("Asia/Bangkok")
    midnight = datetime.now(bangkok).replace(hour=0, minute=0, second=0, microsecond=0)
    a1, a2, a3 = world.a_issues
    today = await _row(db_session, reader, a1, at=midnight.astimezone(UTC) + timedelta(seconds=1))
    yesterday = await _row(db_session, reader, a2, at=midnight.astimezone(UTC) - timedelta(minutes=1))
    weekday = await _row(db_session, reader, a3, at=(midnight - timedelta(days=3, hours=-12)).astimezone(UTC))
    older = await _row(db_session, reader, world.b_issue, at=(midnight - timedelta(days=20, hours=-12)).astimezone(UTC))
    await db_session.commit()

    for path in (PAGE, "/partials/notifications/list/"):
        html = (await auth_client.get(path)).text
        days = re.findall(r'<section class="sp-notif-day" data-day="([\d-]+)"', html)
        headings = re.findall(r'<h2 class="sp-notif-day-heading"[^>]*>([^<]+)</h2>', html)
        assert days == [
            midnight.date().isoformat(),
            (midnight - timedelta(days=1)).date().isoformat(),
            (midnight - timedelta(days=3)).date().isoformat(),
            (midnight - timedelta(days=20)).date().isoformat(),
        ], path
        assert headings[:2] == ["Today", "Yesterday"]
        assert headings[2] == (midnight - timedelta(days=3)).strftime("%A")
        assert headings[3] not in ("Today", "Yesterday") and str((midnight - timedelta(days=20)).day) in headings[3]
        assert _ids(html) == [today.id, yesterday.id, weekday.id, older.id]

    # The same rows in UTC: the row a minute before Bangkok midnight is still "Today"
    # whenever UTC's day had begun by then (it always has: Bangkok is 7 hours ahead).
    reader.timezone = "UTC"
    await db_session.commit()
    html = (await auth_client.get(PAGE)).text
    utc_days = re.findall(r'<section class="sp-notif-day" data-day="([\d-]+)"', html)
    assert utc_days[0] == (midnight - timedelta(minutes=1)).astimezone(UTC).date().isoformat()


async def test_headings_in_the_reader_language(
    auth_client: AsyncClient, db_session: AsyncSession, world: World, reader: User
) -> None:
    reader.language = "th"
    reader.timezone = "Asia/Bangkok"
    await db_session.commit()
    await _row(db_session, reader, world.a_issues[0], minutes_ago=0)
    await db_session.commit()
    html = (await auth_client.get(PAGE)).text
    assert '<h2 class="sp-notif-day-heading" id="sp-notif-day-' in html
    assert "วันนี้" in html


# ---------------------------------------------------------------------------
# The full item
# ---------------------------------------------------------------------------


async def test_full_item_parts(auth_client: AsyncClient, db_session: AsyncSession, world: World, reader: User) -> None:
    a1, a2, _ = world.a_issues
    status = await _row(
        db_session,
        reader,
        a2,
        kind="status_change",
        actor=world.actor,
        minutes_ago=1,
        changes=[{"field": "status_id", "old": str(world.status_new), "new": str(world.status_doing)}],
    )
    mention = await _row(db_session, reader, a1, kind="mention", actor=world.actor, reason="mentioned")
    await db_session.commit()

    html = (await auth_client.get(PAGE)).text
    items = dict(_items(html))
    assert "sp-notif-direct" in items[mention.id] and "sp-notif-unread" in items[mention.id]
    assert "sp-notif-kind-status-change" in items[status.id] and "sp-notif-direct" not in items[status.id]
    block = _block(html, status.id)
    assert '<span class="sp-notif-kind-label">Status change</span>' in block
    assert '<span class="badge-status new">New</span>' in block
    assert '<span class="badge-status in-progress">In Progress</span>' in block
    # Every state's controls are there; CSS shows the ones of the item's state.
    for action in ("read", "unread", "done", "undone", "unwatch"):
        assert f'data-notif-action="{action}"' in block, action
    assert f'aria-describedby="sp-notif-{status.id}-title"' in block
    assert 'name="ids" form="sp-notif-bulk"' in block
    mention_block = _block(html, mention.id)
    assert 'data-notif-action="unwatch"' not in mention_block  # not watching


async def test_an_item_the_reader_can_no_longer_see_has_no_link(
    auth_client: AsyncClient, db_session: AsyncSession, world: World, reader: User
) -> None:
    hidden = await _row(db_session, reader, world.b_issue, kind="comment", actor=world.actor)
    await db_session.commit()
    member = (
        await db_session.execute(
            Member.__table__.select().where(Member.user_id == reader.id, Member.project_id == world.b.id)
        )
    ).first()
    await db_session.execute(Member.__table__.delete().where(Member.id == member.id))
    await db_session.commit()
    clear_role_cache(db_session)

    html = (await auth_client.get(PAGE)).text
    block = _block(html, hidden.id)
    assert "sp-notif-inaccessible" in block
    assert "sp-notif-link" not in block and "Beta page task" not in block and "Maya Chen" not in block
    assert 'data-notif-action="unwatch"' not in block


# ---------------------------------------------------------------------------
# Project suggestions
# ---------------------------------------------------------------------------


async def test_projects_api_searches_key_and_name(auth_client: AsyncClient, reader: User, world: World) -> None:
    def keys(resp) -> list[str]:
        assert resp.status_code == 200, resp.text
        return [p["key"] for p in resp.json()["items"]]

    assert keys(await auth_client.get("/api/v1/projects/", params={"q": "npga"})) == ["NPGA"]
    assert keys(await auth_client.get("/api/v1/projects/", params={"q": "page"})) == ["NPGA", "NPGB"]
    assert keys(await auth_client.get("/api/v1/projects/", params={"q": "Beta"})) == ["NPGB"]
    assert keys(await auth_client.get("/api/v1/projects/", params={"q": "%"})) == []
    resp = await auth_client.get("/api/v1/projects/", params={"q": "page", "limit": 1})
    assert resp.json()["total_count"] == 2 and keys(resp) == ["NPGA"]
