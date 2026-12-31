"""What a restricted chat leaves outside itself: the words an issue copies, the project's settings, the sidebar.

An issue is read by people who may not open the chat it was made from. It holds the chat's words only when whoever made
it asked for the copy; else it is linked to the message, and the link tells people outside nothing.
"""

from __future__ import annotations

from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from specivo.testing.no_ai import AiGuard
from tests.integration.browser_session import browser_headers
from tests.integration.chat_leak_world import (
    MARKERS,
    READERS,
    REDACTED,
    SECOND_CHAT,
    ChatLeakWorld,
    build_chat_leak_world,
)
from tests.integration.conversation_search_world import said
from tests.integration.ingest_world import chat_url
from tests.integration.leak_harness import Surface, alike, as_read, changed, request
from tests.integration.leak_mcp_harness import answer, refresh_rows, tool
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401
from tests.integration.meeting_world import call
from tests.integration.request_world import listed

pytestmark = [
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]

#: What the client writes: a word of its own, so that a search finds it, and no marker of the world.
WORDS = "COPYMARK-5d1e the pump stops at night"
#: People and an agent who see the project's issues and may not open the chat.
OUTSIDE = tuple(r for r in READERS if r.name in ("manager", "project_member", "no_view", "agent_for_project_member"))


@pytest.fixture
async def chats(
    client: AsyncClient, db_session: AsyncSession, no_ai_instance: AiGuard, steady_readings: None
) -> ChatLeakWorld:
    return await build_chat_leak_world(client, db_session)


async def _new_request(client: AsyncClient, cw: ChatLeakWorld) -> dict:
    """The request of a client's message in chat 2, which is for its members only and has no hidden words."""
    who = {"external_user_id": "4417", "display_name": MARKERS["speaker"]}
    event = said("copy", WORDS, minute=30, sender=who, thread={"external_id": "copies"})
    url = chat_url(cw.source, "events/", SECOND_CHAT)
    sent = await call(client, cw.world, "bot", "POST", url, json={"events": [event]})
    assert sent.status_code == 200, sent.text
    rows = await listed(client, cw.world, query="?conversation=2&status=open&limit=100")
    return max(rows, key=lambda row: row["first_number"])


def _surfaces(ref: str) -> tuple[Surface, ...]:
    """Where the text of an issue is read."""
    find = {"q": "COPYMARK", "mode": "keyword", "project_key": "{key}"}
    return (
        Surface("issue", "api", f"/api/v1/issues/{ref}/"),
        Surface("activity", "web", f"/partials/issues/{ref}/activity/"),
        Surface("mentions", "web", f"/partials/issues/{ref}/mentions/"),
        Surface("links", "api", f"/api/v1/issues/{ref}/links/"),
        Surface("quotes", "api", f"/api/v1/issues/{ref}/conversation-quotes/"),
        Surface("list", "api", "/api/v1/projects/{key}/issues/"),
        Surface("search", "api", "/api/v1/search/", params=find),
        Surface("page", "web", f"/issue/{ref}/"),
        Surface("block", "web", f"/partials/issues/{ref}/conversation-quotes/"),
    )


async def _told(client: AsyncClient, db: AsyncSession, cw: ChatLeakWorld, ref: str, *texts: str) -> set[str]:
    """Where people outside read one of *texts* once issue *ref* was made; each of them reads the issue itself."""
    found = set()
    for reader in OUTSIDE:
        for surface in _surfaces(ref):
            resp = await request(client, cw, reader, surface)
            if resp is None:
                continue
            assert resp.status_code == 200, f"{surface.id} as {reader.name}: {resp.text[:200]}"
            if any(text in as_read(resp.text) for text in texts):
                found.add(surface.id)
        if reader.name == "agent_for_project_member":
            shown, failed = await answer(cw, db, reader, tool("specivo_show_issue"), {"issue_ref": ref})
            assert not failed, shown
            if any(text in shown for text in texts):
                found.add("mcp")
    return found


@pytest.mark.parametrize("asked", [None, False, True], ids=["not-said", "refused", "asked"])
async def test_an_issue_holds_the_words_only_when_the_copy_was_asked_for(
    client: AsyncClient, db_session: AsyncSession, chats: ChatLeakWorld, asked: bool | None
) -> None:
    found = await _new_request(client, chats)
    url = f"/api/v1/projects/{chats.key}/conversation-requests/{found['id']}/issue/"
    body: dict[str, Any] = {"subject": "Look at the pump", "tracker_id": chats.ids["tracker"]}
    body |= {} if asked is None else {"copy_quote": asked}
    made = await call(client, chats.world, "author", "POST", url, json=body)
    assert made.status_code == 201 and made.json()["quote_copied"] is bool(asked), made.text
    ref = made.json()["issue_ref"]
    told = await _told(client, db_session, chats, ref, WORDS)
    assert ({"issue", "page", "mcp"} <= told) if asked else not told, told
    # The copy is of the words: not of who wrote them, nor where.
    assert not await _told(client, db_session, chats, ref, *chats.forbidden, REDACTED)
    # Whoever may open the chat reads the message at the issue either way.
    [author] = [r for r in READERS if r.name == "author"]
    quotes = await request(client, chats, author, _surfaces(ref)[3])
    assert quotes is not None and WORDS in quotes.text


@pytest.mark.parametrize("asked", [None, True], ids=["not-said", "asked"])
async def test_a_tool_copies_the_words_only_when_asked(
    client: AsyncClient, db_session: AsyncSession, chats: ChatLeakWorld, asked: bool | None
) -> None:
    # The account that works for nobody is in both chats.
    found = await _new_request(client, chats)
    [maker] = [r for r in READERS if r.name == "autonomous"]
    args = {
        "op": "create_issue",
        "project_key": chats.key,
        "request_id": found["id"],
        "subject": "Look at the pump",
        "tracker": str(chats.ids["tracker"]),
    }
    args |= {} if asked is None else {"copy_quote": asked}
    made, failed = await answer(chats, db_session, maker, tool("specivo_conversation_requests"), args)
    assert not failed, made
    rows = await listed(client, chats.world, query="?conversation=2&status=linked&limit=100")
    [ref] = [row["issue"]["ref"] for row in rows if row["id"] == found["id"]]
    told = await _told(client, db_session, chats, ref, WORDS)
    assert ({"issue", "page", "mcp"} <= told) if asked else not told, told
    assert not await _told(client, db_session, chats, ref, *chats.forbidden, REDACTED)


async def test_a_chat_with_hidden_words_is_not_copied_at_all(
    client: AsyncClient, db_session: AsyncSession, chats: ChatLeakWorld
) -> None:
    url = f"/api/v1/projects/{chats.key}/conversation-requests/{chats.ids['request']}/issue/"
    body = {"subject": "Look at the export", "tracker_id": chats.ids["tracker"], "copy_quote": True}
    made = await call(client, chats.world, "author", "POST", url, json=body)
    assert made.status_code == 201 and made.json()["quote_copied"] is False, made.text
    ref = made.json()["issue_ref"]
    assert not await _told(client, db_session, chats, ref, "Can you look at it", *chats.forbidden, REDACTED)


async def test_the_form_of_a_restricted_chat_does_not_suggest_the_copy(
    client: AsyncClient, chats: ChatLeakWorld
) -> None:
    [author] = [r for r in READERS if r.name == "author"]
    for number, ticked in ((2, False), (3, True)):
        path = f"/projects/{{key}}/conversations/chat/{number}/issue-copying/"
        resp = await request(client, chats, author, Surface("copying", "web", path))
        assert resp is not None and resp.status_code == 200
        [box] = [part for part in resp.text.split("<") if 'name="copy_quote"' in part]
        assert (" checked" in box) is ticked and " disabled" not in box, number


# ---------------------------------------------------------------------------
# The project's settings and the sidebar
# ---------------------------------------------------------------------------

SETTINGS = Surface("settings", "web", "/projects/{key}/settings/")
HOME = Surface("home", "web", "/projects/")
ENTRY = 'data-testid="sidebar-my-requests"'


async def test_the_settings_of_requests_tell_nothing_of_the_chats(
    client: AsyncClient, db_session: AsyncSession, chats: ChatLeakWorld
) -> None:
    """A manager outside sees the tab as without the chats, and saving it, which moves their due times, says no more."""
    [manager] = [r for r in READERS if r.name == "manager"]
    page = await request(client, chats, manager, SETTINGS)
    async with changed(chats, chats.removal()):
        without = await request(client, chats, manager, SETTINGS)
    assert page is not None and without is not None
    assert 'data-testid="request-settings"' in page.text
    assert not [m for m in (*chats.forbidden, REDACTED) if m in as_read(page.text)]
    assert alike(page.text, without.text)

    connection = db_session.bind
    assert isinstance(connection, AsyncConnection)
    headers = await browser_headers(client, chats.users["manager"].login)
    answers = []
    for removal in ((), chats.removal()):
        await db_session.commit()
        savepoint = await connection.begin_nested()
        for statement in removal:
            await db_session.execute(statement.execution_options(synchronize_session=False))
        await db_session.commit()
        saved = await client.patch(f"/api/v1/projects/{chats.key}/", json={"request_gap_hours": 9}, headers=headers)
        assert saved.status_code == 200 and saved.json()["request_gap_hours"] == 9, saved.text
        answers.append(saved.text)
        await db_session.rollback()
        await savepoint.rollback()
        db_session.expire_all()
        await refresh_rows(db_session, chats.world)
    assert not [m for m in (*chats.forbidden, REDACTED) if m in as_read(answers[0])]
    assert alike(*answers)


async def test_the_sidebar_entry_depends_on_the_right_and_not_on_the_chats(
    client: AsyncClient, chats: ChatLeakWorld
) -> None:
    readers = [r for r in READERS if r.web and r.who is not None and r.name != "deactivated"]

    async def entries() -> dict[str, list[str]]:
        """The markup of the entry on a page of each reader; no line when there is none."""
        out = {}
        for reader in readers:
            page = await request(client, chats, reader, HOME)
            assert page is not None and page.status_code == 200, reader.name
            _before, found, after = page.text.partition(ENTRY)
            out[reader.name] = [after.partition("</a>")[0]] if found else []
        return out

    now = await entries()
    async with changed(chats, chats.removal()):
        assert await entries() == now
    has = {name for name, entry in now.items() if entry}
    assert {"author", "member", "manager", "project_member", "chats_only", "admin"} <= has
    assert not has & {"no_view", "former"}
    # A name and a picture: no number that would count requests in chats somebody can no longer open.
    assert len({entry for name in has for entry in now[name]}) == 1
    assert now["author"][0].rstrip().endswith("My client requests")
