"""Who learns of client requests from their pages: only readers of the chat, also from numbers and filters.

``member`` and ``manager`` belong to the project and may not open the chat of ``author`` and ``participant``;
``other_member`` belongs to another project.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.role import Role
from specivo.services.permission_service import clear_role_cache
from specivo.testing.no_ai import AiGuard
from tests.integration.conversation_graph_world import (
    CLIENT_NAME,
    TITLE,
    Chat,
    build_graph_world,
    with_client,
)
from tests.integration.meeting_world import forget_audit_throttle
from tests.integration.request_page_world import counts, get, inbox, inbox_url, rows
from tests.integration.request_world import act, listed

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

ASKED = "Is the crane free on Friday?"
HIDDEN_FROM = ("member", "manager")


@pytest.fixture
async def chat(client: AsyncClient, db_session: AsyncSession, no_ai_instance: AiGuard) -> Chat:
    await forget_audit_throttle()
    chat = await build_graph_world(client, db_session, "RQV", ASKED)
    await with_client(db_session, chat)
    return chat


def _silent(html: str) -> None:
    for secret in (ASKED, TITLE, CLIENT_NAME, "RQV participant"):
        assert secret not in html, secret


async def test_the_inbox_and_its_numbers_are_of_chats_the_reader_may_open(client: AsyncClient, chat: Chat) -> None:
    for who in ("author", "participant"):
        html = await inbox(client, chat.world, who)
        assert counts(html)["open"] == 1 and ASKED in html and CLIENT_NAME in html, who
    for who in HIDDEN_FROM:
        for tab in ("open", "overdue", "resolved"):
            html = await inbox(client, chat.world, who, f"?tab={tab}")
            assert set(counts(html).values()) == {0} and rows(html) == [], (who, tab)
            _silent(html)
    outside = await get(client, chat.world, "other_member", inbox_url(chat.world))
    assert outside.status_code == 404


async def test_names_people_gave_are_text(client: AsyncClient, db_session: AsyncSession, chat: Chat) -> None:
    await db_session.execute(
        text("UPDATE conv.conversations SET title = :t WHERE id = :c"), {"t": '"><i>Dock</i>', "c": chat.id}
    )
    await db_session.execute(
        text("UPDATE clients SET name = :n WHERE name = :old"), {"n": "<b>Zephyr</b>", "old": CLIENT_NAME}
    )
    await db_session.commit()
    html = await inbox(client, chat.world, "author", f"?chat={chat.number}")
    assert "&lt;i&gt;Dock" in html and "&lt;b&gt;Zephyr" in html
    assert "<i>Dock" not in html and "<b>Zephyr" not in html


async def test_a_filter_by_a_hidden_client_reads_like_one_by_none(
    client: AsyncClient, db_session: AsyncSession, chat: Chat
) -> None:
    client_id = await db_session.scalar(text("SELECT id FROM clients WHERE name = :n"), {"n": CLIENT_NAME})
    assert counts(await inbox(client, chat.world, "author", f"?client={client_id}"))["open"] == 1
    # Who sees the project's issues knows its clients anyway, but not that one of them has a chat.
    for who in HIDDEN_FROM:
        known = await inbox(client, chat.world, who, f"?client={client_id}")
        assert set(counts(known).values()) == {0} and ASKED not in known and TITLE not in known, who
    for role in await db_session.scalars(select(Role).where(Role.name.like("RQV %"))):
        role.permissions = ["view_conversations", "manage_conversations"]
    await db_session.commit()
    clear_role_cache(db_session)
    assert counts(await inbox(client, chat.world, "author", f"?client={client_id}"))["open"] == 1
    for who in HIDDEN_FROM:
        hidden = await inbox(client, chat.world, who, f"?client={client_id}")
        missing = await inbox(client, chat.world, who, "?client=2000000000")
        assert counts(hidden) == counts(missing) and "Unknown client" in missing, who
        assert "Unknown client" in hidden, who
        _silent(hidden)


async def test_an_assignee_who_may_not_open_the_chat_any_more_sees_nothing(
    client: AsyncClient, db_session: AsyncSession, chat: Chat
) -> None:
    [request] = await listed(client, chat.world)
    person = chat.world.user("participant").id
    assert (await act(client, chat.world, "author", request, assignee_id=person)).status_code == 200
    mine = await get(client, chat.world, "participant", "/my/conversation-requests/")
    assert rows(mine.text) == [request["id"]] and counts(mine.text)["open"] == 1
    await db_session.execute(
        text("DELETE FROM conv.conversation_members WHERE conversation_id = :c AND user_id = :u"),
        {"c": chat.id, "u": person},
    )
    await db_session.commit()
    mine = await get(client, chat.world, "participant", "/my/conversation-requests/")
    assert rows(mine.text) == [] and set(counts(mine.text).values()) == {0}
    assert ASKED not in mine.text and TITLE not in mine.text


async def test_filters_and_choices_tell_nothing_of_a_hidden_chat(
    client: AsyncClient, db_session: AsyncSession, chat: Chat
) -> None:
    hidden = await inbox(client, chat.world, "member", f"?chat={chat.number}")
    missing = await inbox(client, chat.world, "member", "?chat=77")
    assert "Unknown chat" in hidden and "Unknown chat" in missing
    _silent(hidden)
    choices = await get(client, chat.world, "member", inbox_url(chat.world, "chats/?q=Harbour"))
    assert choices.json() == []


async def test_a_hidden_request_reads_like_none(client: AsyncClient, chat: Chat) -> None:
    [request] = await listed(client, chat.world)
    for tail in ("dialog/link/", "dialog/issue/", "dialog/nothing/", "assignees/"):
        for who in (*HIDDEN_FROM, "other_member"):
            hidden = await get(client, chat.world, who, inbox_url(chat.world, f"{request['id']}/{tail}"))
            missing = await get(client, chat.world, who, inbox_url(chat.world, f"999999/{tail}"))
            assert hidden.status_code == missing.status_code == 404, (who, tail)
            _silent(hidden.text)
    fragment = f"/projects/{chat.world.project.key}/conversations/chat/{chat.number}/requests/"
    copying = fragment.replace("/requests/", "/issue-copying/")
    for who in HIDDEN_FROM:
        assert (await get(client, chat.world, who, f"{fragment}?numbers=1")).status_code == 404
        assert (await get(client, chat.world, who, copying)).status_code == 404


async def test_the_pages_take_no_api_key(client: AsyncClient, chat: Chat) -> None:
    headers = {"Authorization": f"Bearer {chat.world.keys['author']}"}
    for path in (inbox_url(chat.world), "/my/conversation-requests/"):
        answer = await client.get(path, headers=headers, follow_redirects=False)
        assert answer.status_code in (302, 303, 401) and ASKED not in answer.text, path


async def test_the_reports_count_only_open_chats(client: AsyncClient, chat: Chat) -> None:
    base = f"/projects/{chat.world.project.key}/reports/"
    inside = await get(client, chat.world, "author", f"{base}conversation-requests/?from=2026-12-01&to=2026-12-31")
    assert inside.status_code == 200 and CLIENT_NAME in inside.text
    for who in HIDDEN_FROM:
        page = await get(client, chat.world, who, f"{base}conversation-requests/?from=2026-12-01&to=2026-12-31")
        assert 'data-testid="report-empty"' in page.text and CLIENT_NAME not in page.text, who
        activity = await get(client, chat.world, who, f"{base}client-activity/?days=180")
        assert activity.status_code == 200 and "activity-silent" not in activity.text, who
        # The client is named, as in the project's list of clients; its chat is not hinted at.
        assert activity.text.count('data-testid="activity-no-chat"') == 1 and CLIENT_NAME in activity.text, who
        assert 'data-testid="activity-last"' not in activity.text, who
        for secret in (ASKED, TITLE, "RQV participant"):
            assert secret not in activity.text, (who, secret)
    for name in ("conversation-requests", "client-activity"):
        assert (await get(client, chat.world, "other_member", f"{base}{name}/")).status_code == 404
