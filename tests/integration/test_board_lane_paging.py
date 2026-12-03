"""Each lane of an issue board pages on its own, in place, from the lane endpoint.

- The board loads the first page of every lane and each lane's true total
  (one grouped count), not a sample of the first 200 issues.
- ``.../board/lanes/<status id>/?page=N`` returns that lane alone, with the
  board's filters and the reader's visibility; without htmx it is a page.
- Pager links point at the lane endpoint; the board page's own URL and links
  carry no lane state.
- A live refresh keeps the lanes' pages (``lanes=<status id>:<page>``).
- Loading the board runs the same number of queries whatever the number of
  lanes or issues.
"""

from __future__ import annotations

import re
from html import unescape

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import event, insert
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.lookup_cache import invalidate_lookups
from specivo.models.issue import Issue
from specivo.models.lookups import IssueStatus
from specivo.models.member import Member, MemberRole
from specivo.models.project import EnabledModule, Project
from specivo.models.role import Role
from specivo.models.sprint import Sprint
from specivo.models.user import User
from specivo.services.anonymous_access_service import set_anonymous_access_enabled, set_anonymous_permissions
from specivo.services.auth_service import _make_access_token
from specivo.services.permission_service import Permission, clear_role_cache
from specivo.web.boards import parse_lane_pages
from tests.factories.lookups import PriorityFactory, StatusFactory, TrackerFactory
from tests.factories.project import ProjectFactory
from tests.factories.user import AdminUserFactory, UserFactory

pytestmark = [
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.integration,
    pytest.mark.usefixtures("pinned_lookup_cache"),
]

KEY = "BLP"


class World:
    project: Project
    sprint: Sprint
    todo: IssueStatus
    done: IssueStatus
    reader: User  # sees every issue
    own: User  # sees only issues they wrote or are assigned
    tracker_id: int
    priority_id: int
    seq: int = 0


def _cookie(user: User) -> dict[str, str]:
    return {"access_token": _make_access_token(user, get_settings())}


async def _add_issues(db: AsyncSession, w: World, count: int, status: IssueStatus, **fields: object) -> None:
    rows = []
    for _ in range(count):
        w.seq += 1
        rows.append(
            {
                "project_id": w.project.id,
                "project_key": KEY,
                "sequence_number": w.seq,
                "tracker_id": w.tracker_id,
                "status_id": status.id,
                "priority_id": w.priority_id,
                "author_id": w.reader.id,
                "subject": f"Card {w.seq:03d}",
                "is_private": False,
                "lft": 1,
                "rgt": 2,
                "root_id": None,
                **fields,
            }
        )
    await db.execute(insert(Issue), rows)
    w.project.issue_sequence = w.seq
    await db.commit()


@pytest_asyncio.fixture
async def world(db_session: AsyncSession) -> World:
    db = db_session
    w = World()
    w.reader = UserFactory.build(login="blp_reader", status="active")
    w.own = UserFactory.build(login="blp_own", status="active")
    db.add_all([w.reader, w.own])
    await db.flush()
    w.todo = StatusFactory.build(name="BLP Todo", position=951, category="backlog")
    w.done = StatusFactory.build(name="BLP Done", position=952, category="done")
    db.add_all([w.todo, w.done])
    await db.flush()
    tracker = TrackerFactory.build(name="BLP Task", default_status_id=w.todo.id)
    priority = PriorityFactory.build(name="BLP Normal", position=951)
    w.project = ProjectFactory.build(key=KEY, identifier=KEY.lower(), name="Lane paging", is_public=False)
    db.add_all([tracker, priority, w.project])
    await db.flush()
    w.tracker_id, w.priority_id = tracker.id, priority.id
    db.add(EnabledModule(project_id=w.project.id, name="issue_tracking"))
    for user, visibility in ((w.reader, "all"), (w.own, "own")):
        role = Role(name=f"BLP {visibility}", permissions=["view_issues"], builtin=0, issues_visibility=visibility)
        db.add(role)
        await db.flush()
        member = Member(user_id=user.id, project_id=w.project.id)
        db.add(member)
        await db.flush()
        db.add(MemberRole(member_id=member.id, role_id=role.id))
    w.sprint = Sprint(project_id=w.project.id, name="BLP Sprint", status="active")
    db.add(w.sprint)
    await db.commit()
    invalidate_lookups()
    clear_role_cache(db)
    yield w
    invalidate_lookups()
    clear_role_cache(db)


def _lane_url(status: IssueStatus, query: str = "") -> str:
    return f"/partials/projects/{KEY}/issues/board/lanes/{status.id}/" + (f"?{query}" if query else "")


def _lane(html: str, status: IssueStatus) -> str:
    match = re.search(
        rf'<div class="kanban-column" data-status-id="{status.id}".*?(?=<div class="kanban-column"|$)', html, re.S
    )
    assert match, f"no lane for {status.name}"
    return match.group(0)


def _cards(html: str) -> list[str]:
    return re.findall(r'<div class="kanban-card-title">([^<]*)</div>', html)


_HX = {"HX-Request": "true"}


async def test_a_lane_over_two_hundred_issues_has_its_true_total_and_pages(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    await _add_issues(db_session, w, 205, w.done)
    await _add_issues(db_session, w, 3, w.todo)

    board = await client.get(f"/projects/{KEY}/issues/?view=board&status=all", cookies=_cookie(w.reader))
    assert board.status_code == 200
    done_lane = _lane(board.text, w.done)
    assert '<span class="kanban-count">205</span>' in done_lane
    assert "1–10 of 205" in done_lane
    assert "208 issues total" in board.text and "205 of 208 done" in " ".join(board.text.split())
    # Pager links fetch the lane in place; the board URL carries no lane state.
    nxt = re.search(r'href="([^"]*)" hx-get="([^"]*)"[^>]*data-lane-nav="next"', done_lane, re.S)
    assert nxt and nxt.group(1) == nxt.group(2)
    assert unescape(nxt.group(1)) == _lane_url(w.done, "view=board&status=all&page=2")
    assert "col_" not in board.text and "_offset" not in board.text

    # The last page of the lane, from the lane endpoint: cards 201-205 in board order (newest first).
    lane = await client.get(_lane_url(w.done, "status=all&page=21"), cookies=_cookie(w.reader), headers=_HX)
    assert lane.status_code == 200
    assert lane.text.lstrip().startswith('<div class="kanban-column"')
    assert "201–205 of 205" in lane.text
    assert 'data-lane-page="21"' in lane.text
    assert len(_cards(lane.text)) == 5
    assert 'data-lane-range="Showing 201–205 of 205"' in lane.text
    assert 'data-lane-nav="next"' not in lane.text and 'data-lane-nav="prev"' in lane.text

    # A page past the end of the lane shows its last page.
    past = await client.get(_lane_url(w.done, "status=all&page=99"), cookies=_cookie(w.reader), headers=_HX)
    assert 'data-lane-page="21"' in past.text and "201–205 of 205" in past.text


async def test_the_lane_applies_the_board_filters(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    w = world
    await _add_issues(db_session, w, 12, w.todo)
    await _add_issues(db_session, w, 7, w.todo, assigned_to_id=w.own.id)

    lane = await client.get(
        _lane_url(w.todo, f"assigned_to_id={w.own.id}&board_per_col=5"), cookies=_cookie(w.reader), headers=_HX
    )
    assert "1–5 of 7" in lane.text and len(_cards(lane.text)) == 5
    # The pager keeps the filters.
    nxt = re.search(r'href="([^"]*)"[^>]*data-lane-nav="next"', lane.text, re.S)
    assert nxt
    assert unescape(nxt.group(1)) == _lane_url(w.todo, f"assigned_to_id={w.own.id}&board_per_col=5&page=2")
    unfiltered = await client.get(_lane_url(w.todo, "board_per_col=5&page=2"), cookies=_cookie(w.reader), headers=_HX)
    assert "6–10 of 19" in unfiltered.text


async def test_the_lane_shows_only_issues_the_reader_may_see(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    await _add_issues(db_session, w, 30, w.todo)
    await _add_issues(db_session, w, 3, w.todo, assigned_to_id=w.own.id)
    writer = UserFactory.build(login="blp_writer", status="active")
    db_session.add(writer)
    await db_session.flush()
    await _add_issues(db_session, w, 2, w.todo, is_private=True, author_id=writer.id)

    mine = await client.get(_lane_url(w.todo), cookies=_cookie(w.own), headers=_HX)
    assert '<span class="kanban-count">3</span>' in mine.text and len(_cards(mine.text)) == 3
    everyone = await client.get(_lane_url(w.todo), cookies=_cookie(w.reader), headers=_HX)
    # Private issues stay hidden from a member who did not write them and is not assigned.
    assert "1–10 of 33" in everyone.text

    outsider = UserFactory.build(login="blp_outsider", status="active")
    db_session.add(outsider)
    await db_session.commit()
    refused = await client.get(_lane_url(w.todo), cookies=_cookie(outsider), headers=_HX)
    assert refused.status_code == 404
    unknown = await client.get(
        f"/partials/projects/{KEY}/issues/board/lanes/999999/", cookies=_cookie(w.reader), headers=_HX
    )
    assert unknown.status_code == 404


async def test_without_htmx_the_lane_is_a_page_with_a_way_back(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    await _add_issues(db_session, w, 12, w.todo)
    page = await client.get(_lane_url(w.todo, "tracker_id=&page=2"), cookies=_cookie(w.reader))
    assert page.status_code == 200
    assert "<html" in page.text and "11–12 of 12" in page.text
    back = re.search(r'href="([^"]*)" class="sp-btn sp-btn-ghost">Back to the board', page.text)
    assert back and unescape(back.group(1)) == f"/projects/{KEY}/issues/?tracker_id=&view=board"


async def test_a_live_refresh_keeps_each_lanes_page(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    await _add_issues(db_session, w, 25, w.todo)
    frag = await client.get(
        f"/partials/projects/{KEY}/issues/board/?lanes={w.todo.id}:3,{w.done.id}:2,junk", cookies=_cookie(w.reader)
    )
    lane = _lane(frag.text, w.todo)
    assert 'data-lane-page="3"' in lane and "21–25 of 25" in lane
    # An empty lane has no second page.
    assert 'data-lane-page="1"' in _lane(frag.text, w.done)
    assert "lanes=" not in frag.text


async def test_the_sprint_board_pages_its_lanes_and_knows_every_card(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    await _add_issues(db_session, w, 13, w.todo, sprint_id=w.sprint.id)
    await _add_issues(db_session, w, 4, w.todo)
    page = await client.get(f"/projects/{KEY}/sprints/{w.sprint.id}/board/", cookies=_cookie(w.reader))
    assert page.status_code == 200
    lane = _lane(page.text, w.todo)
    assert "1–10 of 13" in lane
    ids = re.search(r'data-board-ids="([^"]*)"', page.text).group(1).split(",")
    # Every issue of the sprint, also those on a lane page not shown, so live events find them.
    assert len(ids) == 13
    second = await client.get(
        f"/partials/projects/{KEY}/sprints/{w.sprint.id}/board/lanes/{w.todo.id}/?page=2",
        cookies=_cookie(w.reader),
        headers=_HX,
    )
    assert second.status_code == 200 and "11–13 of 13" in second.text


async def test_a_sprint_of_another_project_has_no_lanes(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    other = ProjectFactory.build(key="BLPO", identifier="blpo", name="Other")
    db_session.add(other)
    await db_session.flush()
    foreign = Sprint(project_id=other.id, name="Foreign", status="active")
    db_session.add(foreign)
    await db_session.commit()
    url = f"/partials/projects/{KEY}/sprints/{foreign.id}/board/lanes/{w.todo.id}/"
    resp = await client.get(url, cookies=_cookie(w.reader), headers=_HX)
    assert resp.status_code == 404


async def test_an_anonymous_reader_pages_a_lane_by_reloading_the_board(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    admin = AdminUserFactory.build(login="blp_admin", status="active")
    db_session.add(admin)
    w.project.is_public = True
    await db_session.flush()
    await set_anonymous_permissions(db_session, w.project, [Permission.VIEW_ISSUES], admin)
    await set_anonymous_access_enabled(db_session, True, admin, confirmed_projects=[KEY])
    await db_session.commit()
    clear_role_cache(db_session)
    await _add_issues(db_session, w, 25, w.todo)
    await _add_issues(db_session, w, 12, w.done)

    page = await client.get(f"/projects/{KEY}/issues/?view=board&status=all&lanes={w.done.id}:2")
    assert page.status_code == 200
    todo = _lane(page.text, w.todo)
    # No partial for an anonymous reader: the link reloads the page and keeps the other lane's page.
    assert "hx-get" not in todo and "/partials/" not in todo
    nxt = re.search(r'href="([^"]*)"[^>]*data-lane-nav="next"', todo, re.S)
    lanes = f"{w.done.id}%3A2%2C{w.todo.id}%3A2"
    assert unescape(nxt.group(1)) == f"/projects/{KEY}/issues/?view=board&status=all&lanes={lanes}"
    assert "11–12 of 12" in _lane(page.text, w.done)
    second = await client.get(unescape(nxt.group(1)))
    assert "11–20 of 25" in _lane(second.text, w.todo)


async def test_parse_lane_pages() -> None:
    assert parse_lane_pages("3:2,5:4") == {3: 2, 5: 4}
    assert parse_lane_pages("3:1,x:2,4:,:5,7:-1,8:2:3") == {}
    assert parse_lane_pages("") == {}
    assert len(parse_lane_pages(",".join(f"{i}:2" for i in range(200)))) == 50


async def _count_board_queries(client: AsyncClient, db: AsyncSession, user: User) -> int:
    url = f"/projects/{KEY}/issues/?view=board&status=all"
    await client.get(url, cookies=_cookie(user))
    statements: list[str] = []

    def _record(conn, cursor, statement, *args) -> None:
        if not statement.lstrip().upper().startswith(("SAVEPOINT", "RELEASE SAVEPOINT", "ROLLBACK TO SAVEPOINT")):
            statements.append(statement)

    engine = db.bind.sync_engine  # type: ignore[union-attr]
    event.listen(engine, "before_cursor_execute", _record)
    try:
        resp = await client.get(url, cookies=_cookie(user))
    finally:
        event.remove(engine, "before_cursor_execute", _record)
    assert resp.status_code == 200
    return len(statements)


async def test_loading_the_board_takes_a_fixed_number_of_queries(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    w = world
    await _add_issues(db_session, w, 1, w.todo)
    await _add_issues(db_session, w, 1, w.todo, assigned_to_id=w.own.id)
    small = await _count_board_queries(client, db_session, w.reader)

    extra = [StatusFactory.build(name=f"BLP Extra {n}", position=960 + n, category="active") for n in range(4)]
    db_session.add_all(extra)
    await db_session.commit()
    invalidate_lookups()
    await _add_issues(db_session, w, 120, w.done)
    for status in extra:
        await _add_issues(db_session, w, 30, status, assigned_to_id=w.own.id)
    large = await _count_board_queries(client, db_session, w.reader)

    assert large == small, f"{small} queries for 2 issues, {large} for 242 issues in 6 lanes"
