"""The inbox of client requests, its dialogs, and the marks and suggestions on the page of a chat."""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.request import Request
from specivo.models.role import Role
from specivo.models.security_audit import SecurityAuditLog
from specivo.services import request_pages
from specivo.services.permission_service import clear_role_cache
from specivo.testing.no_ai import AiGuard
from tests.integration.chat_page_world import item as message_item
from tests.integration.chat_page_world import items, view
from tests.integration.concept_helpers import give_provider
from tests.integration.ingest_world import message, sent
from tests.integration.meeting_world import World, add_issue, call
from tests.integration.request_page_world import actions, counts, get, inbox, inbox_url, minutes_ago, row, rows
from tests.integration.request_world import (
    act,
    as_now,
    build_request_world,
    client_says,
    configure,
    link_to,
    listed,
    one_request,
    staff_says,
    with_staff,
)
from tests.integration.suggestion_world import AGENT, join_chat, propose, signed_in
from tests.integration.suggestion_world import item as suggestion

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]
serial = pytest.mark.serial

WORDS = "The gate at <b>berth 4</b> stays shut."


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    """The whole module runs with no AI configured, and any call to one fails the test."""
    return await build_request_world(db_session, "RQP")


# ---------------------------------------------------------------------------
# The inbox
# ---------------------------------------------------------------------------


async def test_an_empty_inbox_says_what_comes_here(client: AsyncClient, world: World) -> None:
    html = await inbox(client, world, "author")
    assert 'data-testid="requests-empty"' in html and counts(html) == {"open": 0, "overdue": 0, "resolved": 0}
    assert 'data-testid="request-filters"' not in html and 'data-testid="sidebar-project-conversations"' in html
    mine = await get(client, world, "author", "/my/conversation-requests/")
    assert mine.status_code == 200 and "Nothing is assigned to you" in mine.text


@serial
async def test_a_request_goes_through_the_tabs(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    source = await with_staff(client, db_session, world)
    request = await one_request(client, world, source, WORDS)
    html = await inbox(client, world, "author")
    assert counts(html) == {"open": 1, "overdue": 1, "resolved": 0} and rows(html) == [request["id"]]
    shown = row(html, request["id"])
    assert "&lt;b&gt;berth 4&lt;/b&gt;" in shown and "<b>berth" not in shown
    assert f"/projects/{world.project.key}/conversations/chat/1/?at=1#p1" in shown
    assert 'data-testid="request-overdue"' in shown and "Reply was due" in shown and "Nobody assigned" in shown
    assert actions(shown) == ["issue", "link", "assign", "dismiss"]

    await sent(client, world, source, staff_says("a1", 5, text="On it"))
    html = await inbox(client, world, "author")
    assert counts(html) == {"open": 0, "overdue": 0, "resolved": 1} and rows(html) == []
    assert "No client waits for a reply." in html
    resolved = await inbox(client, world, "author", "?tab=resolved")
    assert rows(resolved) == [request["id"]]
    assert "Answered " in row(resolved, request["id"]) and actions(row(resolved, request["id"])) == ["reopen"]


@serial
async def test_what_settled_a_request_is_said(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    source = await with_staff(client, db_session, world)
    request = await one_request(client, world, source, WORDS)
    resp = await act(client, world, "author", request, "dismiss", reason="Only <i>thanks</i>")
    assert resp.status_code == 200, resp.text
    shown = row(await inbox(client, world, "author", "?tab=resolved"), request["id"])
    assert "No reply needed, said RQP author: Only &lt;i&gt;thanks&lt;/i&gt;" in " ".join(shown.split())

    assert (await act(client, world, "author", await as_now(client, world, request), "reopen")).status_code == 200
    issue = await add_issue(db_session, world, "Gate")
    assert (await link_to(client, db_session, world, source, 1, issue.display_key)).status_code == 201
    shown = row(await inbox(client, world, "author", "?tab=resolved"), request["id"])
    assert f"{issue.display_key}</a>" in shown and actions(shown) == []
    # One who may open the chat and not the issue learns only that there is one.
    await join_chat(db_session, world, source, "participant")
    issue.is_private, issue.author_id = True, world.user("author").id
    await db_session.commit()
    shown = row(await inbox(client, world, "participant", "?tab=resolved"), request["id"])
    assert items(shown, "request-outcome") == ["Linked to an issue"]
    assert issue.display_key not in shown and issue.subject not in shown


@serial
async def test_answered_requests_wait_for_an_issue_where_the_project_wants_one(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    source = await with_staff(client, db_session, world)
    request = await one_request(client, world, source, WORDS)
    await sent(client, world, source, staff_says("a1", 5, text="On it"))
    # Without the setting an address that names the tab falls back to the open ones.
    assert "unlinked" not in counts(await inbox(client, world, "author", "?tab=unlinked"))
    await configure(client, world, request_requires_issue=True)
    await sent(client, world, source, client_says("c2", 60 * 24, text="And the lamp?"), staff_says("a2", 60 * 24 + 5))
    html = await inbox(client, world, "author", "?tab=unlinked")
    waiting = rows(html)
    assert counts(html)["unlinked"] == len(waiting) >= 1
    shown = row(html, waiting[-1])
    assert "An issue was due" in shown and 'data-testid="request-no-issue"' in shown
    assert {"issue", "link", "reopen"} <= set(actions(shown))
    assert request["id"] not in rows(await inbox(client, world, "author"))


@serial
async def test_filters_narrow_the_list_and_the_tabs(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    source = await with_staff(client, db_session, world)
    request = await one_request(client, world, source, WORDS)
    author = world.user("author").id
    empty = await inbox(client, world, "author", f"?assignee={author}")
    assert counts(empty) == {"open": 0, "overdue": 0, "resolved": 0} and "No requests match" in empty
    assert (await act(client, world, "author", request, assignee_id=author)).status_code == 200
    html = await inbox(client, world, "author", f"?assignee={author}&chat=1")
    assert rows(html) == [request["id"]] and "Assigned to RQP author" in html
    assert f"tab=overdue&amp;assignee={author}&amp;chat=1" in html
    for tail in ("?chat=99", "?client=2000000000", "?assignee=2000000000", "?client=x"):
        assert counts(await inbox(client, world, "author", tail))["open"] == 0, tail
    mine = await get(client, world, "author", "/my/conversation-requests/")
    assert rows(mine.text) == [request["id"]] and 'data-testid="request-filters"' not in mine.text
    other = await get(client, world, "manager", "/my/conversation-requests/")
    assert rows(other.text) == []

    chats = await get(client, world, "author", inbox_url(world, "chats/?q=harb"))
    assert [c["id"] for c in chats.json()] == [1]


@serial
async def test_a_reader_without_rights_gets_no_buttons(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    source = await with_staff(client, db_session, world)
    await join_chat(db_session, world, source, "participant")
    request = await one_request(client, world, source, WORDS)
    html = await inbox(client, world, "participant")
    assert rows(html) == [request["id"]] and actions(html) == []
    page = (await view(client, world, "participant", "chat/1/")).text
    assert 'data-testid="request-marker"' in page and "data-sp-request-do=" not in page
    for kind in ("issue", "link", "assign", "dismiss"):
        refused = await get(client, world, "participant", inbox_url(world, f"{request['id']}/dialog/{kind}/"))
        assert refused.status_code == 403, kind
    people = await get(client, world, "participant", inbox_url(world, f"{request['id']}/assignees/"))
    assert people.status_code == 403


@serial
async def test_the_reports_are_offered_to_who_may_read_them(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    assert 'data-testid="section-request-report"' in await inbox(client, world, "author")
    await _change_editors(db_session, world, without="view_issues")
    html = await inbox(client, world, "author")
    assert 'data-testid="section-chats"' in html and "section-request-report" not in html
    report = await get(client, world, "author", f"/projects/{world.project.key}/reports/conversation-requests/")
    assert report.status_code == 404


@serial
async def test_a_person_the_reader_may_not_list_is_someone(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    source = await with_staff(client, db_session, world)
    request = await one_request(client, world, source, WORDS)
    stranger = world.user("other_member")
    await db_session.execute(update(Request).where(Request.id == request["id"]).values(assignee_id=stranger.id))
    # Every role of the author: one that lists all users is enough to name anybody.
    await db_session.execute(update(Role).values(users_visibility="members_of_visible_projects"))
    await db_session.commit()
    clear_role_cache(db_session)
    html = await inbox(client, world, "author")
    assert "Assigned to Someone" in row(html, request["id"]) and "RQP other member" not in html
    dialog = (await get(client, world, "author", inbox_url(world, f"{request['id']}/dialog/assign/"))).text
    [field] = [line for line in dialog.splitlines() if 'name="assigned_to_id"' in line]
    assert 'value=""' in field and "Chosen: Someone" in dialog and "None" not in dialog
    # A filter by the person tells no more than one by somebody who does not exist.
    asked = await inbox(client, world, "author", f"?assignee={stranger.id}")
    missing = await inbox(client, world, "author", "?assignee=2000000000")
    assert counts(asked) == counts(missing) and "Unknown person" in asked and "Unknown person" in missing
    report = await get(client, world, "author", f"/projects/{world.project.key}/reports/conversation-requests/")
    assert '<th scope="row">Someone</th>' in report.text and "assignee=None" not in report.text


@serial
async def test_a_look_at_the_pages_is_no_refused_attempt(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    source = await with_staff(client, db_session, world)
    await join_chat(db_session, world, source, "participant")
    await one_request(client, world, source, WORDS)
    denied = select(func.count()).select_from(SecurityAuditLog)
    before = await db_session.scalar(denied)
    await inbox(client, world, "participant")
    await view(client, world, "participant", "chat/1/requests/")
    assert await db_session.scalar(denied) == before


async def _change_editors(db: AsyncSession, world: World, without: str = "", **fields: object) -> None:
    role = await db.scalar(select(Role).where(Role.name == f"{world.prefix} Editor"))
    assert role is not None
    role.permissions = [name for name in role.permissions if name != without]
    for name, value in fields.items():
        setattr(role, name, value)
    await db.commit()
    clear_role_cache(db)


# ---------------------------------------------------------------------------
# The dialogs
# ---------------------------------------------------------------------------


@serial
async def test_a_dialog_shows_the_beginning_of_a_long_request(
    client: AsyncClient, db_session: AsyncSession, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = await with_staff(client, db_session, world)
    request = await one_request(client, world, source, *(f"Line {n}" for n in range(1, 10)))
    url = inbox_url(world, f"{request['id']}/dialog/dismiss/")
    html = (await get(client, world, "author", url)).text
    assert "Line 5" in html and "Line 6" not in html and "and 4 more messages" in html
    monkeypatch.setattr(request_pages, "COUNTED_MESSAGES", 7)
    assert "and at least 2 more messages" in (await get(client, world, "author", url)).text


@serial
async def test_search_fields_take_any_characters(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    source = await with_staff(client, db_session, world)
    request = await one_request(client, world, source, WORDS)
    chats = await get(client, world, "author", inbox_url(world, "chats/?q=Harb%00"))
    assert chats.status_code == 200 and len(chats.json()) == 1
    people = await get(client, world, "author", inbox_url(world, f"{request['id']}/assignees/?q=%00autho%1f"))
    assert people.status_code == 200 and len(people.json()) == 1
    for tail in ("?q=a%00b", "chat/1/?q=a%00b", "chat/1/messages/?q=a%00b", "clients/?q=a%00b"):
        page = await get(client, world, "author", f"/projects/{world.project.key}/conversations/{tail}")
        assert page.status_code == 200, tail


@serial
async def test_the_issue_dialog_of_a_members_chat_does_not_copy_the_words(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    source = await with_staff(client, db_session, world)
    request = await one_request(client, world, source, WORDS, "Since Monday")
    page = await get(client, world, "author", inbox_url(world, f"{request['id']}/dialog/issue/"))
    assert page.status_code == 200 and "no-store" in page.headers["cache-control"]
    html = page.text
    [box] = [line for line in html.splitlines() if 'name="copy_quote"' in line]
    assert "checked" not in box and "disabled" not in box
    assert "open to its members only" in html and "Since Monday" in html and "&lt;b&gt;berth" in html

    body = {"subject": "Gate", "tracker_id": world.tracker_id, "copy_quote": False}
    url = f"/api/v1/projects/{world.project.key}/conversation-requests/{request['id']}/issue/"
    assert f'data-url="{url}"' in html
    made = await call(client, world, "author", "POST", url, json=body)
    assert made.status_code == 201, made.text
    issue = await call(client, world, "author", "GET", f"/api/v1/issues/{made.json()['issue_ref']}/")
    assert "berth" not in (issue.json()["description"] or "")


@serial
async def test_a_dialog_is_for_the_request_as_it_is_now(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    source = await with_staff(client, db_session, world)
    request = await one_request(client, world, source, WORDS)
    dialogs = inbox_url(world, f"{request['id']}/dialog/")
    assign = await get(client, world, "author", f"{dialogs}assign/")
    assert f'data-version="{request["lock_version"]}"' in assign.text
    assert (await get(client, world, "author", f"{dialogs}reopen/")).status_code == 404
    link = await get(client, world, "author", f"{dialogs}link/")
    assert "request-suggested" not in link.text  # no embedding model: nothing about suggestions
    assert (await act(client, world, "author", request, "dismiss")).status_code == 200
    assert (await get(client, world, "author", f"{dialogs}dismiss/")).status_code == 409


@serial
async def test_only_people_who_may_open_the_chat_can_be_assigned(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    source = await with_staff(client, db_session, world)
    await join_chat(db_session, world, source, "participant")
    request = await one_request(client, world, source, WORDS)
    url = inbox_url(world, f"{request['id']}/assignees/")
    found = (await get(client, world, "author", url)).json()
    assert {p["name"] for p in found} == {"RQP admin", "RQP author", "RQP participant"}
    assert [p["id"] for p in (await get(client, world, "author", f"{url}?q=PARTIC")).json()] == [
        world.user("participant").id
    ]
    assert (await get(client, world, "author", f"{url}?q=%25")).json() == []


# ---------------------------------------------------------------------------
# The page of a chat
# ---------------------------------------------------------------------------


@serial
async def test_a_chat_marks_the_requests_that_wait(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    source = await with_staff(client, db_session, world)
    recent = client_says("c2", minutes_ago(30), text="A new thing")
    await sent(client, world, source, client_says("c1", 1, text=WORDS), staff_says("a1", 2, text="Seen"), recent)
    page = (await view(client, world, "author", "chat/1/")).text
    assert 'data-testid="request-marker"' not in message_item(page, 1)
    mark = message_item(page, 3)
    assert 'data-testid="request-marker"' in mark and 'data-testid="request-overdue"' not in mark
    assert "Reply due" in mark and "min of working time" in mark
    # The fragment a live event reads has the same mark, and the list of messages comes with it too.
    fragment = (await view(client, world, "author", "chat/1/requests/?numbers=1,2,3")).text
    assert 'data-for="3"' in fragment and 'data-for="1"' not in fragment
    window = (await view(client, world, "author", "chat/1/messages/?numbers=3")).text
    assert 'data-testid="request-marker"' in window
    window = (await view(client, world, "author", "chat/1/messages/?numbers=2")).text
    assert "request-marker" not in window
    await sent(client, world, source, staff_says("a2", minutes_ago(1), text="Done"))
    assert "data-for" not in (await view(client, world, "author", "chat/1/requests/?numbers=1,2,3")).text
    too_many = ",".join(str(n) for n in range(1, request_pages.MARKS_LIMIT + 2))
    for wrong in (too_many, "x", "0"):
        assert (await view(client, world, "author", f"chat/1/requests/?numbers={wrong}")).status_code == 422, wrong


@serial
async def test_without_a_provider_and_a_model_nothing_speaks_of_suggestions(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    source = await with_staff(client, db_session, world)
    request = await one_request(client, world, source, WORDS)
    for path in (
        f"/projects/{world.project.key}/conversations/chat/1/",
        inbox_url(world),
        inbox_url(world, f"{request['id']}/dialog/link/"),
    ):
        html = (await get(client, world, "author", path)).text
        for name in ("suggest-run", "suggest-explain", "request-suggested", 'data-testid="request-suggestion'):
            assert name not in html, (path, name)


@serial
async def test_what_an_agent_suggested_waits_for_a_person(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    source = await with_staff(client, db_session, world)
    await join_chat(db_session, world, source, AGENT, "participant")
    await configure(client, world, conversation_request_rule="marked_only")
    await sent(client, world, source, message("1", WORDS))
    resp = await propose(client, db_session, world, source, suggestion("request", [1], "The gate at"))
    assert resp.status_code == 200 and resp.json()["items"][0]["status"] == "proposed", resp.text
    page = (await view(client, world, "author", "chat/1/")).text
    assert items(page, "suggestion-by") == ["Suggested by RQP agent for author on behalf of RQP author"]
    assert "This looks like a client request" in page and "&lt;b&gt;berth" in page
    # No provider: the page says how an agent does it instead of offering a button that cannot work.
    assert 'data-testid="suggest-explain"' in page and "suggest-run" not in page
    await give_provider(db_session, world.project)
    page = (await view(client, world, "author", "chat/1/")).text
    assert 'data-testid="suggest-run"' in page and "suggest-explain" not in page
    # Who may not decide sees nothing of it.
    assert "request-suggestion" not in (await view(client, world, "participant", "chat/1/")).text


@serial
async def test_words_that_were_hidden_are_hidden_here_too(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    source = await with_staff(client, db_session, world)
    request = await one_request(client, world, source, "The code is 7731")
    url = f"/api/v1/projects/{world.project.key}/conversations/chat/1/passages/1/redact/"
    assert (await signed_in(client, world, "author", "POST", url, json={})).status_code == 200
    [left] = await listed(client, world)
    assert left["id"] == request["id"]
    for path in (inbox_url(world), inbox_url(world, f"{request['id']}/dialog/link/")):
        html = (await get(client, world, "author", path)).text
        assert "7731" not in html and "[redacted]" in html, path
    issue = (await get(client, world, "author", inbox_url(world, f"{request['id']}/dialog/issue/"))).text
    [box] = [line for line in issue.splitlines() if 'name="copy_quote"' in line]
    assert "disabled" in box and "Text in this chat was hidden" in issue
