"""The notifications REST API, the two HTML fragments and the issue page's mark-read-on-open.

Covers:
- ``GET /api/v1/notifications/``: the filters combine, unknown values are a
  422, a project or issue the reader cannot see a 404, cursor paging returns
  every row once while new rows arrive;
- ``GET .../counts/``, ``GET .../{id}/``, ``PATCH .../{id}/`` (read, done,
  unread with a merge, undone), ``POST .../bulk/`` by ids and by filter;
- another user's id is a 404 on the single-row routes and skipped by bulk;
- a project-limited API key sees and changes only its projects' rows;
- a row whose issue the reader lost access to is returned without subject,
  excerpt, link or actor names, in JSON and in both fragments;
- ``notification.changed`` is queued once per state change, after commit;
- ``/partials/notifications/popup/`` and ``/partials/notifications/list/``;
- opening the issue page marks the issue's unread rows read;
- the interim inbox page renders the rows; the dashboard and the header bell say the count.
"""

from __future__ import annotations

import base64
import re
from dataclasses import dataclass
from datetime import timedelta

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.models.issue import Issue
from specivo.models.member import Member, MemberRole
from specivo.models.notification import Notification
from specivo.models.project import EnabledModule, Project, ProjectKeyAlias
from specivo.models.role import Role
from specivo.models.user import User
from specivo.realtime.envelope import MessageType
from specivo.realtime.events import user_topic
from specivo.services.api_key_service import ApiKeyService
from specivo.services.permission_service import clear_role_cache
from tests.factories.issue import IssueFactory
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.notification import NotificationFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import UserFactory

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

API = "/api/v1/notifications/"


@dataclass
class World:
    a: Project
    b: Project
    actor: User
    a_issues: list[Issue]
    b_issue: Issue


async def _member(db: AsyncSession, user: User, project: Project) -> Member:
    role = Role(name=f"NAP-{project.key}-{user.id}", permissions=["view_issues"], builtin=0, issues_visibility="all")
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
    tracker, status, priority = TrackerFactory.build(), StatusFactory.build(), PriorityFactory.build()
    a = ProjectFactory.build(key="NAPA", identifier="napa", name="Notification API A", is_public=False)
    b = ProjectFactory.build(key="NAPB", identifier="napb", name="Notification API B", is_public=False)
    actor = UserFactory.build(login="nap_actor", display_name="Maya Chen")
    db.add_all([tracker, status, priority, a, b, actor])
    await db.flush()
    db.add_all([EnabledModule(project_id=p.id, name="issue_tracking") for p in (a, b)])

    def issue(project: Project, n: int, subject: str) -> Issue:
        return IssueFactory.build(
            project_id=project.id,
            project_key=project.key,
            sequence_number=n,
            tracker_id=tracker.id,
            status_id=status.id,
            priority_id=priority.id,
            author_id=actor.id,
            subject=subject,
        )

    a_issues = [issue(a, n, f"Alpha task {n}") for n in range(1, 4)]
    b_issue = issue(b, 1, "Beta secret task")
    db.add_all([*a_issues, b_issue])
    await _member(db, actor, a)
    await _member(db, actor, b)
    await db.commit()
    return World(a, b, actor, a_issues, b_issue)


async def _row(
    db: AsyncSession,
    user: User,
    issue: Issue,
    *,
    kind: str = "comment",
    minutes_ago: int = 0,
    read: bool = False,
    done: bool = False,
    actor: User | None = None,
) -> Notification:
    at = utcnow() - timedelta(minutes=minutes_ago)
    row = NotificationFactory.build(
        user_id=user.id,
        kind=kind,
        project_id=issue.project_id,
        issue_id=issue.id,
        actor_id=actor.id if actor else None,
        last_event_at=at,
        read_at=at if read or done else None,
        done_at=at if done else None,
    )
    db.add(row)
    await db.flush()
    return row


@pytest_asyncio.fixture
async def reader(auth_client: AsyncClient, db_session: AsyncSession, world: World) -> User:
    """The signed-in user of ``auth_client``, a member of both projects."""
    user = auth_client.state.user
    await _member(db_session, user, world.a)
    await _member(db_session, user, world.b)
    await db_session.commit()
    clear_role_cache(db_session)
    return user


def _ids(resp) -> list[int]:
    assert resp.status_code == 200, resp.text
    return [i["id"] for i in resp.json()["items"]]


# ---------------------------------------------------------------------------
# List
# ---------------------------------------------------------------------------


async def test_filters_combine(auth_client: AsyncClient, db_session: AsyncSession, world: World, reader: User) -> None:
    a1, a2, a3 = world.a_issues
    unread_comment = await _row(db_session, reader, a1, kind="comment", minutes_ago=1, actor=world.actor)
    read_status = await _row(db_session, reader, a2, kind="status_change", minutes_ago=2, read=True)
    done_mention = await _row(db_session, reader, a3, kind="mention", minutes_ago=3, done=True)
    b_comment = await _row(db_session, reader, world.b_issue, kind="comment", minutes_ago=4)
    await db_session.commit()

    assert _ids(await auth_client.get(API)) == [unread_comment.id, read_status.id, b_comment.id]
    assert _ids(await auth_client.get(API, params={"state": "unread"})) == [unread_comment.id, b_comment.id]
    assert _ids(await auth_client.get(API, params={"state": "done"})) == [done_mention.id]
    assert len(_ids(await auth_client.get(API, params={"state": "all"}))) == 4
    assert _ids(await auth_client.get(API, params={"kind": ["comment", "mention"], "state": "all"})) == [
        unread_comment.id,
        done_mention.id,
        b_comment.id,
    ]
    assert _ids(await auth_client.get(API, params={"kind": "comment", "project_key": "napb"})) == [b_comment.id]
    assert _ids(await auth_client.get(API, params={"issue_ref": a2.display_key})) == [read_status.id]
    assert _ids(await auth_client.get(API, params={"issue_ref": a2.display_key, "state": "unread"})) == []

    body = (await auth_client.get(API)).json()
    assert body["unread_count"] == 2 and body["next_cursor"] is None
    first = body["items"][0]
    assert first["title"] == "Maya Chen commented"
    assert first["subject"]["ref"] == a1.display_key and first["subject"]["url"] == f"/issue/{a1.display_key}/"
    assert first["project"] == {"key": "NAPA", "name": "Notification API A"}
    assert first["actors"][0]["name"] == "Maya Chen" and first["accessible"] is True


async def test_unknown_filter_values_are_422_and_unseen_projects_404(
    auth_client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    for params in ({"state": "archived"}, {"kind": "reaction"}, {"cursor": "garbage"}, {"limit": 0}, {"limit": 101}):
        resp = await auth_client.get(API, params=params)
        assert resp.status_code == 422, (params, resp.text)
    # Not a member of either project here: as unknown as a key that names nothing.
    for params in ({"project_key": "NAPA"}, {"project_key": "NOPE"}, {"issue_ref": world.b_issue.display_key}):
        resp = await auth_client.get(API, params=params)
        assert resp.status_code == 404, (params, resp.text)
        assert resp.json()["errors"][0]["code"] == "not_found"


async def test_cursor_paging_returns_every_row_once_while_rows_arrive(
    auth_client: AsyncClient, db_session: AsyncSession, world: World, reader: User
) -> None:
    issue = world.a_issues[0]
    old = [await _row(db_session, reader, issue, kind="status_change", minutes_ago=10 + n, read=True) for n in range(5)]
    await db_session.commit()

    seen: list[int] = []
    resp = await auth_client.get(API, params={"limit": 2})
    seen += _ids(resp)
    cursor = resp.json()["next_cursor"]
    while cursor:
        # A new row between two page requests is newer than the cursor.
        await _row(db_session, reader, world.a_issues[1], kind="issue_change", read=True)
        await db_session.commit()
        resp = await auth_client.get(API, params={"limit": 2, "cursor": cursor})
        seen += _ids(resp)
        cursor = resp.json()["next_cursor"]
    assert seen == [r.id for r in old]


async def test_counts(auth_client: AsyncClient, db_session: AsyncSession, world: World, reader: User) -> None:
    a1, a2, a3 = world.a_issues
    await _row(db_session, reader, a1, kind="mention")
    await _row(db_session, reader, a2, kind="mention")
    await _row(db_session, reader, a3, kind="comment")
    await _row(db_session, reader, a3, kind="status_change", read=True)
    await db_session.commit()
    resp = await auth_client.get(f"{API}counts/")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total"] == 3
    assert body["by_kind"] == {
        "mention": 2,
        "assignment": 0,
        "comment": 1,
        "status_change": 0,
        "issue_change": 0,
        "new_issue": 0,
        "meeting": 0,
        "conversation": 0,
        "system": 0,
    }


# ---------------------------------------------------------------------------
# One row, state changes
# ---------------------------------------------------------------------------


async def test_get_and_another_users_id_is_404_everywhere(
    auth_client: AsyncClient, admin_client: AsyncClient, db_session: AsyncSession, world: World, reader: User
) -> None:
    row = await _row(db_session, reader, world.a_issues[0])
    await db_session.commit()

    resp = await auth_client.get(f"{API}{row.id}/")
    assert resp.status_code == 200 and resp.json()["id"] == row.id

    assert (await admin_client.get(f"{API}{row.id}/")).status_code == 404
    assert (await admin_client.patch(f"{API}{row.id}/", json={"read": True})).status_code == 404
    bulk = await admin_client.post(f"{API}bulk/", json={"action": "done", "ids": [row.id]})
    assert bulk.status_code == 200 and bulk.json() == {"updated": 0, "unread_count": 0}
    assert (await auth_client.get(f"{API}{row.id}/")).json()["read_at"] is None  # untouched
    assert (await auth_client.get(f"{API}{2**63 - 1}/")).status_code == 404
    assert (await auth_client.get(f"{API}{2**63}/")).status_code == 422


async def test_patch_read_done_and_their_reverse(
    auth_client: AsyncClient, db_session: AsyncSession, world: World, reader: User, realtime_recorder
) -> None:
    row = await _row(db_session, reader, world.a_issues[0])
    await db_session.commit()
    realtime_recorder.flush()
    url = f"{API}{row.id}/"

    read = await auth_client.patch(url, json={"read": True})
    assert read.status_code == 200, read.text
    assert read.json()["read_at"] is not None and read.json()["done_at"] is None
    [event] = realtime_recorder.flush()
    assert event.type == MessageType.NOTIFICATION_CHANGED
    assert event.topics == (user_topic(reader.id),)
    assert event.payload == {"reason": "read", "notification_id": row.id}

    # Nothing changes, nothing is published.
    assert (await auth_client.patch(url, json={"read": True})).status_code == 200
    assert realtime_recorder.flush() == []

    unread = (await auth_client.patch(url, json={"read": False})).json()
    assert unread["read_at"] is None
    assert [e.payload for e in realtime_recorder.flush()] == [{"reason": "updated", "notification_id": row.id}]

    done = (await auth_client.patch(url, json={"done": True})).json()
    assert done["done_at"] is not None and done["read_at"] is not None  # done implies read
    assert [e.payload["reason"] for e in realtime_recorder.flush()] == ["done"]
    assert _ids(await auth_client.get(API)) == []

    undone = (await auth_client.patch(url, json={"done": False})).json()
    assert undone["done_at"] is None and undone["read_at"] is not None  # back in the inbox, read
    back = (await auth_client.patch(url, json={"done": True})).json()
    assert back["done_at"] is not None
    both = (await auth_client.patch(url, json={"done": False, "read": False})).json()
    assert both["done_at"] is None and both["read_at"] is None

    for body in ({}, {"done": True, "read": False}, {"read": "maybe"}):
        resp = await auth_client.patch(url, json=body)
        assert resp.status_code == 422, (body, resp.text)


async def test_mark_unread_merges_with_the_unread_row_of_its_group(
    auth_client: AsyncClient, db_session: AsyncSession, world: World, reader: User
) -> None:
    issue = world.a_issues[0]
    older = await _row(db_session, reader, issue, kind="comment", minutes_ago=30, read=True)
    newer = await _row(db_session, reader, issue, kind="comment", minutes_ago=5)
    await db_session.commit()

    resp = await auth_client.patch(f"{API}{older.id}/", json={"read": False})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["id"] == newer.id  # the newer row survives
    assert body["event_count"] == 2 and body["read_at"] is None
    assert (await auth_client.get(f"{API}{older.id}/")).status_code == 404
    count = await db_session.scalar(
        select(func.count()).select_from(Notification).where(Notification.user_id == reader.id)
    )
    assert count == 1


async def test_bulk_by_ids_and_by_filter(
    auth_client: AsyncClient, db_session: AsyncSession, world: World, reader: User, realtime_recorder
) -> None:
    a1, a2, a3 = world.a_issues
    r1 = await _row(db_session, reader, a1, kind="comment")
    r2 = await _row(db_session, reader, a2, kind="mention")
    r3 = await _row(db_session, reader, a3, kind="status_change")
    rb = await _row(db_session, reader, world.b_issue, kind="comment")
    await db_session.commit()
    realtime_recorder.flush()

    resp = await auth_client.post(f"{API}bulk/", json={"action": "done", "ids": [r1.id, r2.id, 999_999_999]})
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"updated": 2, "unread_count": 2}
    assert [e.payload for e in realtime_recorder.flush()] == [{"reason": "bulk"}]

    resp = await auth_client.post(
        f"{API}bulk/", json={"action": "read", "filter": {"state": "unread", "project_key": "NAPB"}}
    )
    assert resp.json() == {"updated": 1, "unread_count": 1}
    assert [e.payload for e in realtime_recorder.flush()] == [{"reason": "read", "notification_id": rb.id}]

    # "Mark all read".
    resp = await auth_client.post(f"{API}bulk/", json={"action": "read", "filter": {"state": "unread"}})
    assert resp.json() == {"updated": 1, "unread_count": 0}
    assert [e.payload for e in realtime_recorder.flush()] == [{"reason": "read", "notification_id": r3.id}]
    resp = await auth_client.post(f"{API}bulk/", json={"action": "read", "filter": {"state": "unread"}})
    assert resp.json() == {"updated": 0, "unread_count": 0}
    assert realtime_recorder.flush() == []  # nothing changed, nothing published

    resp = await auth_client.post(
        f"{API}bulk/", json={"action": "undone", "filter": {"state": "done", "kind": ["mention"]}}
    )
    assert resp.json()["updated"] == 1
    assert _ids(await auth_client.get(API, params={"kind": "mention"})) == [r2.id]
    resp = await auth_client.post(f"{API}bulk/", json={"action": "unread", "filter": {"issue_ref": a3.display_key}})
    assert resp.json() == {"updated": 1, "unread_count": 1}
    assert _ids(await auth_client.get(API, params={"state": "unread"})) == [r3.id]


async def test_bulk_validation(auth_client: AsyncClient, world: World, reader: User) -> None:
    for body in (
        {"action": "read"},
        {"action": "read", "ids": [1], "filter": {"state": "unread"}},
        {"action": "archive", "ids": [1]},
        {"action": "read", "ids": list(range(1, 502))},
        {"action": "read", "filter": {"state": "snoozed"}},
        {"action": "read", "filter": {"kind": ["reaction"]}},
    ):
        resp = await auth_client.post(f"{API}bulk/", json=body)
        assert resp.status_code == 422, (body, resp.text)
    resp = await auth_client.post(f"{API}bulk/", json={"action": "read", "filter": {"project_key": "NOPE"}})
    assert resp.status_code == 404
    ok = await auth_client.post(f"{API}bulk/", json={"action": "read", "ids": list(range(1, 501))})
    assert ok.status_code == 200


# ---------------------------------------------------------------------------
# API key project limit
# ---------------------------------------------------------------------------


async def test_a_project_limited_key_sees_and_changes_only_its_projects(
    agent_client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    agent = agent_client.state.user
    await _member(db_session, agent, world.a)
    await _member(db_session, agent, world.b)
    in_a = await _row(db_session, agent, world.a_issues[0], kind="mention")
    in_b = await _row(db_session, agent, world.b_issue, kind="mention")
    _key, limited = await ApiKeyService().create_key(
        db_session, user_id=agent.id, name="nap-limited", scopes={"projects": [world.a.key]}, check_scope_access=False
    )
    await db_session.commit()
    clear_role_cache(db_session)

    assert set(_ids(await agent_client.get(API))) == {in_a.id, in_b.id}

    agent_client.headers["Authorization"] = f"Bearer {limited}"
    assert _ids(await agent_client.get(API)) == [in_a.id]
    assert (await agent_client.get(f"{API}counts/")).json()["total"] == 1
    assert (await agent_client.get(f"{API}{in_b.id}/")).status_code == 404
    assert (await agent_client.patch(f"{API}{in_b.id}/", json={"done": True})).status_code == 404
    assert (await agent_client.get(API, params={"project_key": world.b.key})).status_code == 404

    resp = await agent_client.post(f"{API}bulk/", json={"action": "read", "filter": {"state": "unread"}})
    assert resp.json() == {"updated": 1, "unread_count": 0}
    await db_session.refresh(in_b)
    assert in_b.read_at is None  # outside the key's projects: untouched

    agent_client.headers["Authorization"] = f"Bearer {agent_client.state.raw_key}"
    assert (await agent_client.get(f"{API}counts/")).json()["total"] == 1


# ---------------------------------------------------------------------------
# Lost access
# ---------------------------------------------------------------------------


async def test_a_row_about_an_issue_the_reader_lost_is_shown_without_its_content(
    auth_client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    user = auth_client.state.user
    member = await _member(db_session, user, world.b)
    row = await _row(db_session, user, world.b_issue, kind="comment", actor=world.actor)
    await db_session.commit()
    clear_role_cache(db_session)
    assert (await auth_client.get(f"{API}{row.id}/")).json()["subject"]["title"] == "Beta secret task"

    await db_session.delete(member)
    await db_session.commit()
    clear_role_cache(db_session)

    item = (await auth_client.get(f"{API}{row.id}/")).json()
    assert item["accessible"] is False
    assert item["title"] == "An item you can no longer access"
    assert item["subject"] is None and item["project"] is None and item["excerpt"] is None
    assert item["actors"] == [] and item["changes"] == []
    for path in ("/partials/notifications/popup/", "/partials/notifications/list/"):
        html = (await auth_client.get(path)).text
        assert "An item you can no longer access" in html, path
        for secret in ("Beta secret task", world.b_issue.display_key, "Maya Chen", "/issue/"):
            assert secret not in html, (path, secret)


# ---------------------------------------------------------------------------
# Fragments
# ---------------------------------------------------------------------------


def _no_inline_code(html: str) -> None:
    lowered = html.lower()
    assert "style=" not in lowered and "<script" not in lowered and " on" + "click=" not in lowered


async def test_popup_shows_eight_inbox_items_unread_first(
    auth_client: AsyncClient, db_session: AsyncSession, world: World, reader: User
) -> None:
    issue = world.a_issues[0]
    newest_read = [
        await _row(db_session, reader, issue, kind="status_change", minutes_ago=n, read=True) for n in range(6)
    ]
    unread = [
        await _row(db_session, reader, world.a_issues[n], kind="comment", minutes_ago=20 + n, actor=world.actor)
        for n in range(3)
    ]
    await _row(db_session, reader, issue, kind="mention", minutes_ago=0, done=True)
    await db_session.commit()

    resp = await auth_client.get("/partials/notifications/popup/")
    assert resp.status_code == 200, resp.text
    html = resp.text
    _no_inline_code(html)
    order = [int(i) for i in re.findall(r'<li class="sp-notif-item[^>]*?data-notif-id="(\d+)"', html)]
    assert order == [r.id for r in unread] + [r.id for r in newest_read[:5]]
    assert 'data-unread-count="3"' in html
    assert "Maya Chen commented" in html and "/my/notifications/" in html
    assert "sp-notif-item-compact" in html and "sp-notif-select" not in html

    await auth_client.post(f"{API}bulk/", json={"action": "done", "filter": {"state": "all"}})
    assert "all caught up" in (await auth_client.get("/partials/notifications/popup/")).text


async def test_list_fragment_pages_with_the_filters(
    auth_client: AsyncClient, db_session: AsyncSession, world: World, reader: User
) -> None:
    rows = [
        await _row(db_session, reader, world.a_issues[n % 3], kind="comment", minutes_ago=n, actor=world.actor)
        for n in range(3)
    ]
    await _row(db_session, reader, world.a_issues[0], kind="mention", minutes_ago=1)
    await db_session.commit()

    resp = await auth_client.get("/partials/notifications/list/", params={"kind": "comment", "per_page": 2})
    assert resp.status_code == 200, resp.text
    html = resp.text
    _no_inline_code(html)
    assert f'data-notif-id="{rows[0].id}"' in html and f'data-notif-id="{rows[1].id}"' in html
    assert f'data-notif-id="{rows[2].id}"' not in html
    assert "sp-notif-item-full" in html and "sp-notif-select" in html and 'data-notif-action="done"' in html
    assert 'data-notif-action="unwatch"' in html  # the rows' reason is "watching"
    assert "sp-notif-load-more" in html
    fragment_url = html.split('data-fragment-url="', 1)[1].split('"', 1)[0].replace("&amp;", "&")
    assert fragment_url.startswith("/partials/notifications/list/?state=inbox&kind=comment&per_page=2&cursor=")

    rest = await auth_client.get(fragment_url)
    assert f'data-notif-id="{rows[2].id}"' in rest.text and "sp-notif-load-more" not in rest.text
    assert "No notifications." not in rest.text  # no empty state on a later page

    page = await auth_client.get(fragment_url.replace("/partials/notifications/list/", "/my/notifications/"))
    assert page.status_code == 200 and "Alpha task" in page.text

    assert (await auth_client.get("/partials/notifications/list/", params={"kind": "reaction"})).status_code == 422
    assert (await auth_client.get("/partials/notifications/list/", params={"project_key": "NOPE"})).status_code == 404


async def test_fragments_send_a_visitor_to_the_login_page(client: AsyncClient) -> None:
    for path in ("/partials/notifications/popup/", "/partials/notifications/list/"):
        resp = await client.get(path, follow_redirects=False)
        assert resp.status_code == 302 and resp.headers["location"].startswith("/login/"), path


# ---------------------------------------------------------------------------
# Issue page, interim pages
# ---------------------------------------------------------------------------


async def test_opening_the_issue_page_marks_its_notifications_read(
    auth_client: AsyncClient, db_session: AsyncSession, world: World, reader: User, realtime_recorder
) -> None:
    a1, a2, _ = world.a_issues
    on_issue = [await _row(db_session, reader, a1, kind=k) for k in ("comment", "status_change")]
    elsewhere = await _row(db_session, reader, a2, kind="comment")
    await db_session.commit()
    realtime_recorder.flush()

    resp = await auth_client.get(f"/issue/{a1.display_key}/")
    assert resp.status_code == 200, resp.text
    for row in [*on_issue, elsewhere]:
        await db_session.refresh(row)
    assert all(r.read_at is not None for r in on_issue)
    assert elsewhere.read_at is None
    changed = [e for e in realtime_recorder.flush() if e.type == MessageType.NOTIFICATION_CHANGED]
    assert [e.payload for e in changed] == [{"reason": "bulk"}]

    await auth_client.get(f"/issue/{a1.display_key}/")
    assert realtime_recorder.flush() == []  # nothing left to mark


async def test_the_inbox_page_renders_the_rows_and_the_dashboard_the_count(
    auth_client: AsyncClient, db_session: AsyncSession, world: World, reader: User
) -> None:
    a1, a2, a3 = world.a_issues
    await _row(db_session, reader, a1, kind="comment", minutes_ago=1, actor=world.actor)
    await _row(db_session, reader, a2, kind="assignment", minutes_ago=2, actor=world.actor)
    await _row(db_session, reader, a3, kind="status_change", minutes_ago=3, actor=world.actor)
    await db_session.commit()

    page = await auth_client.get("/my/notifications/", params={"per_page": 2})
    assert page.status_code == 200, page.text
    assert "Maya Chen commented" in page.text and "Alpha task 1" in page.text
    assert "cursor=" in page.text
    assert "Maya Chen changed the status" not in page.text
    assert (await auth_client.get("/my/notifications/", params={"state": "bogus"})).status_code == 422

    # The dashboard no longer lists rows for the header; the bell loads them when it opens.
    dashboard = await auth_client.get("/")
    assert dashboard.status_code == 200, dashboard.text
    assert "3 unread notifications" in dashboard.text
    assert (
        'class="sp-notif-badge" aria-hidden="true" :hidden="hasNoUnread" x-text="badgeText">3</span>' in dashboard.text
    )


# ---------------------------------------------------------------------------
# Hostile input
# ---------------------------------------------------------------------------


def _cursor(raw: str) -> str:
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


CRAFTED_CURSORS = [
    _cursor(f"2026-11-27T10:00:00+00:00|{2**63}"),  # beyond BIGINT
    _cursor("2026-11-27T10:00:00+00:00|0"),
    _cursor("2026-11-27T10:00:00+00:00|-5"),
    _cursor("2026-11-27T10:00:00+00:00|" + "9" * 100),  # far beyond BIGINT, within the length limit
    _cursor("0001-01-01T00:00:00+05:00|1"),  # before year 1 in UTC
    _cursor("9999-12-31T23:59:59-05:00|1"),  # after year 9999 in UTC
    _cursor("2026-11-27T10:00:00|1"),  # naive
]


@pytest.mark.parametrize("path", [API, "/partials/notifications/list/", "/my/notifications/"])
async def test_a_crafted_cursor_is_422_on_every_list(auth_client: AsyncClient, path: str) -> None:
    for cursor in CRAFTED_CURSORS:
        resp = await auth_client.get(path, params={"cursor": cursor})
        assert resp.status_code == 422, (path, cursor[:40], resp.status_code, resp.text[:200])
        assert resp.json()["errors"][0]["message"] == "Invalid cursor"


async def test_bulk_ids_outside_the_bigint_range_are_422(auth_client: AsyncClient) -> None:
    for bad in (2**63, 0, -1):
        resp = await auth_client.post(f"{API}bulk/", json={"action": "read", "ids": [1, bad]})
        assert resp.status_code == 422, (bad, resp.text)
    ok = await auth_client.post(f"{API}bulk/", json={"action": "read", "ids": [2**63 - 1]})
    assert ok.status_code == 200 and ok.json()["updated"] == 0


async def test_a_retired_key_of_an_unseen_project_does_not_reveal_the_current_key(
    auth_client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    # The private project B was once called NAPOLD; the reader is no member of it.
    db_session.add(ProjectKeyAlias(project_id=world.b.id, old_key="NAPOLD", renamed_by_id=world.actor.id))
    await db_session.commit()

    for method, path, kwargs in (
        ("get", API, {"params": {"project_key": "napold"}}),
        ("get", "/partials/notifications/list/", {"params": {"project_key": "napold"}}),
        ("post", f"{API}bulk/", {"json": {"action": "read", "filter": {"project_key": "napold"}}}),
    ):
        resp = await getattr(auth_client, method)(path, **kwargs)
        assert resp.status_code == 404, (path, resp.text)
        assert world.b.key not in resp.text, path
        assert resp.json()["errors"][0]["message"] == "Project 'napold' not found"

    resp = await auth_client.get(API, params={"issue_ref": str(world.b_issue.id)})
    assert resp.status_code == 404
    assert world.b_issue.display_key not in resp.text
