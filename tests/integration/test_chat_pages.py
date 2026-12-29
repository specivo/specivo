"""The pages of a project's chats: every state of the list and of a chat, its windows, forms and fragments."""

from __future__ import annotations

import json
import re

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import Conversation
from specivo.models.project import EnabledModule
from specivo.testing.no_ai import AiGuard
from specivo.testing.sql_recorder import recorded_statements
from tests.integration.chat_page_world import FIRST, SCRIPT, VOICE, busy_chat, item, items, numbers, submit, view
from tests.integration.chat_people_world import CLIENT
from tests.integration.chat_world import chat, chat_row, create_chat
from tests.integration.ingest_world import chat_url, create_source, make_code, message, sent
from tests.integration.meeting_world import World, call
from tests.integration.request_world import build_request_world, with_staff

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    """The whole module runs with no AI configured, and any call to one fails the test."""
    return await build_request_world(db_session, "CPG")


# ---------------------------------------------------------------------------
# The list and connecting a chat
# ---------------------------------------------------------------------------


async def test_an_empty_list_explains_the_bot_and_offers_to_connect(client: AsyncClient, world: World) -> None:
    page = await view(client, world, "author")
    assert page.status_code == 200 and page.headers["cache-control"] == "private, no-store"
    assert 'data-testid="chats-empty"' in page.text and "notice" in page.text
    assert 'data-testid="chat-connect"' in page.text and 'data-testid="connect-no-source"' in page.text
    assert 'data-testid="sidebar-project-conversations"' in page.text
    reader = await view(client, world, "member")
    assert 'data-testid="chats-empty"' in reader.text and "chat-connect" not in reader.text
    # Only an administrator is sent to where bots are registered.
    sources = 'href="/admin/conversations/sources/"'
    assert sources not in page.text
    assert sources in (await view(client, world, "admin")).text


async def test_the_list_filters_and_says_what_each_chat_is(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    await create_chat(client, world, title="Harbour rollout")
    paused = await create_chat(client, world, title="Old <i>yard</i>", access="project")
    await db_session.execute(
        text("UPDATE conv.conversations SET status = 'paused' WHERE project_id = :p AND number = :n"),
        {"p": world.project.id, "n": paused["number"]},
    )
    await db_session.commit()
    everything = (await view(client, world, "author")).text
    assert "Old &lt;i&gt;yard&lt;/i&gt;" in everything and "<i>yard" not in everything
    assert 'data-testid="chat-restricted"' in everything and 'data-status="paused"' in everything
    only = (await view(client, world, "author", "?status=paused")).text
    assert "Harbour rollout" not in only and "yard" in only
    none = (await view(client, world, "author", "?q=nothing")).text
    assert 'data-testid="chats-none"' in none


@pytest.mark.serial
async def test_a_code_from_the_dialog_connects_a_chat(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    source = await create_source(client, world)
    made = await submit(client, world, "author", "connect/", htmx=True, access="members")
    assert made.status_code == 200 and "no-store" in made.headers["cache-control"]
    [command] = items(made.text, "connect-command")
    state = re.search(r"/conversations/(connect/\d+/)", made.text)
    assert command.startswith("/connect ") and state is not None
    assert (await view(client, world, "author", state.group(1))).status_code == 204
    assert (await view(client, world, "manager", state.group(1))).status_code in (403, 404)

    body = {"title": "Harbour group", "type": "group", "connect_code": command.removeprefix("/connect ")}
    assert (await call(client, world, "bot", "PUT", chat_url(source), json=body)).status_code == 201
    done = await view(client, world, "author", state.group(1))
    assert 'data-testid="connect-done"' in done.text and "Harbour group" in done.text
    assert f"/projects/{world.project.key}/conversations/chat/1/" in done.text
    row = await chat_row(db_session, world, 1)
    assert row.access == "members"


async def test_an_expired_code_says_so_and_readers_make_none(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    await create_source(client, world)
    await make_code(client, world)
    await db_session.execute(text("UPDATE conv.connect_codes SET expires_at = now() - interval '1 minute'"))
    code_id = await db_session.scalar(text("SELECT max(id) FROM conv.connect_codes"))
    await db_session.commit()
    gone = await view(client, world, "author", f"connect/{code_id}/")
    assert 'data-testid="connect-expired"' in gone.text and 'data-testid="connect-again"' in gone.text
    assert (await submit(client, world, "member", "connect/", access="members")).status_code == 403
    assert (await submit(client, world, "outsider", "connect/", access="members")).status_code == 404


# ---------------------------------------------------------------------------
# Messages
# ---------------------------------------------------------------------------


@pytest.mark.serial
async def test_every_sort_of_message(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    await busy_chat(client, db_session, world)
    page = await view(client, world, "author", "chat/1/")
    html = page.text
    assert page.status_code == 200 and numbers(html) == list(range(1, 10))
    assert SCRIPT not in html and "&lt;script&gt;alert(&#39;x&#39;)&lt;/script&gt; &amp; &lt;b&gt;bold" in item(html, 2)
    assert "sp-visually-hidden" in item(html, 2).split("data-sp-speaker-name")[0], "the same turn names nobody twice"

    answer = item(html, 3)
    assert "In reply to Dana Wong" in answer and "?at=1#p1" in answer and FIRST in answer
    voice = item(html, 4)
    assert 'data-mark="transcribed"' in voice and "0:14" in voice and "48 KB" in voice
    assert voice.count(VOICE) == 1, "the transcript is the text, not said twice"
    edited = item(html, 5)
    assert 'data-mark="edited"' in edited and "tab=history&amp;message=5" in edited
    assert "Thread, 2 messages" in item(html, 6)
    gone = item(html, 8)
    assert "[deleted]" in gone and "data-deleted" in gone and "Gone soon" not in html
    assert "not recorded" in item(html, 9)
    assert len(items(html, "chat-day")) == 2
    assert 'data-testid="chat-deletions"' in html, "Telegram does not report deletions"

    history = (await view(client, world, "author", "chat/1/?tab=history&message=5")).text
    assert 'data-testid="history-diff"' in history and "new " in history


@pytest.mark.serial
async def test_threads_search_and_a_lost_message(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    await busy_chat(client, db_session, world)
    html = (await view(client, world, "author", "chat/1/")).text
    link = re.search(r"\?thread=(\d+)", html)
    assert link is not None
    thread = (await view(client, world, "author", f"chat/1/?thread={link.group(1)}")).text
    assert numbers(thread) == [6, 7] and "message-thread" not in thread
    found = (await view(client, world, "author", "chat/1/?q=quote")).text
    assert numbers(found) == [5, 6] and 'data-testid="message-context"' in found
    assert 'data-testid="chat-no-match"' in (await view(client, world, "author", "chat/1/?q=zebra")).text
    lost = (await view(client, world, "author", "chat/1/?at=400")).text
    assert 'data-testid="chat-lost"' in lost and numbers(lost) == list(range(1, 10))
    assert "sp-chat-scroll-start" not in html, "all of a short chat opens at its last message too"


@pytest.mark.serial
async def test_older_messages_are_a_plain_link_and_a_fragment(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    source = await with_staff(client, db_session, world)
    await sent(client, world, source, *(message(str(n), f"Line {n}", minute=n) for n in range(1, 121)))
    last = (await view(client, world, "author", "chat/1/")).text
    assert numbers(last) == list(range(71, 121)) and "messages-newer" not in last
    older = re.search(r'href="[^"]*/chat/1/\?(before=71)"', last)
    assert older is not None, "the link works without a script"
    page = (await view(client, world, "author", "chat/1/?before=71")).text
    part = (await view(client, world, "author", "chat/1/messages/?before=71")).text
    assert numbers(page) == numbers(part) == list(range(21, 71))
    assert "before=21" in page and "after=70" in page
    assert "<html" not in part and "before=21" in part and "after=70" not in part, "it joins what is there"
    newer = (await view(client, world, "author", "chat/1/messages/?after=20")).text
    assert "after=70" in newer and "before=21" not in newer
    first = (await view(client, world, "author", "chat/1/?before=21")).text
    after = (await view(client, world, "author", "chat/1/?after=20")).text
    opens_at_start = ["sp-chat-scroll-start" in html for html in (last, page, first, after)]
    assert opens_at_start == [False, False, True, True], "where the region opens without a script"
    lost = (await view(client, world, "author", "chat/1/?before=400")).text
    assert 'data-testid="chat-lost"' in lost and numbers(lost) == numbers(last), "a link to a message that expired"
    end = (await view(client, world, "author", "chat/1/messages/?before=400")).text
    assert 'data-testid="messages-gone"' in end and not numbers(end)
    around = numbers((await view(client, world, "author", "chat/1/?at=40")).text)
    assert 40 in around and len(around) <= 51
    assert numbers((await view(client, world, "author", "chat/1/messages/?numbers=3,5")).text) == [3, 5]
    assert (await view(client, world, "author", "chat/1/messages/?numbers=x")).status_code == 422


@pytest.mark.serial
async def test_the_number_of_statements_does_not_grow_with_the_messages(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    source = await busy_chat(client, db_session, world)

    async def statements() -> int:
        with recorded_statements(db_session) as seen:
            assert (await view(client, world, "author", "chat/1/")).status_code == 200
        return len(seen)

    await statements()  # what the first page of a process caches
    few = await statements()
    people = [{"external_user_id": f"9{n}", "display_name": f"Guest {n}"} for n in range(6)]
    events = [
        message(f"m{n}", f"Line {n}", minute=2000 + n, sender=people[n % 6], reply_to_external_id="1")
        for n in range(30)
    ]
    await sent(client, world, source, *events)
    assert await statements() <= few


@pytest.mark.serial
async def test_empty_paused_and_archived_chats(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    await create_chat(client, world)
    empty = (await view(client, world, "author", "chat/1/")).text
    assert 'data-testid="chat-empty"' in empty
    for status in ("paused", "archived"):
        row = await chat_row(db_session, world, 1)
        saved = await submit(
            client,
            world,
            "author",
            "chat/1/settings/",
            title=row.title,
            access="members",
            status=status,
            client_id="",
            days="",
            lock_version=row.lock_version,
        )
        assert saved.status_code == 303, saved.text
        assert f'data-testid="chat-{status}"' in (await view(client, world, "author", "chat/1/")).text


async def test_with_the_module_off_every_page_is_404(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    await create_chat(client, world, access="project")
    module = await db_session.scalar(
        select(EnabledModule).where(EnabledModule.project_id == world.project.id, EnabledModule.name == "conversations")
    )
    await db_session.delete(module)
    await db_session.commit()
    for tail in ("", "chat/1/", "chat/1/messages/", "clients/"):
        assert (await view(client, world, "admin", tail)).status_code == 404, tail
    overview = await client.get(
        f"/projects/{world.project.key}/", headers={"Authorization": f"Bearer {world.keys['admin']}"}
    )
    assert "sidebar-project-conversations" not in overview.text


# ---------------------------------------------------------------------------
# Hiding
# ---------------------------------------------------------------------------


@pytest.mark.serial
async def test_hidden_text_is_gone_for_everyone_and_only_administrators_find_it_in_the_history(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    from tests.integration.browser_session import browser_headers

    await busy_chat(client, db_session, world)
    row = await chat_row(db_session, world, 1)
    row.access = "project"
    await db_session.commit()
    for who, offered in (("author", True), ("member", False)):
        headers = await browser_headers(client, world.user(who).login)
        page = await client.get(f"/projects/{world.project.key}/conversations/chat/1/", headers=headers)
        assert ('data-testid="menu-redact"' in page.text) is offered
        assert ('data-testid="menu-delete"' in page.text) is offered
    url = chat(world, 1, "passages/1/redact/")
    assert (await call(client, world, "author", "POST", url, json={})).status_code == 403, "an API key hides nothing"
    headers = await browser_headers(client, world.user("author").login)
    assert (await client.post(url, json={}, headers=headers)).status_code == 200
    signed_in = {who: await browser_headers(client, world.user(who).login) for who in ("author", "member", "admin")}
    for who, headers in signed_in.items():
        page = (await view(client, world, who, "chat/1/")).text
        assert "[redacted]" in item(page, 1) and FIRST not in page, who
        assert FIRST not in (await view(client, world, who, "chat/1/messages/?q=gate")).text
        history = await client.get(
            f"/projects/{world.project.key}/conversations/chat/1/?tab=history&message=1", headers=headers
        )
        assert (FIRST in history.text) is (who == "admin"), who
        token = await view(client, world, who, "chat/1/?tab=history&message=1")
        assert FIRST not in token.text, "a login token is not a browser"
        gone = await client.get(
            f"/projects/{world.project.key}/conversations/chat/1/?tab=history&message=8", headers=headers
        )
        assert "Gone soon" not in gone.text, "deleted in the app and not held: gone for good"


# ---------------------------------------------------------------------------
# People, members, settings
# ---------------------------------------------------------------------------


@pytest.mark.serial
async def test_saying_who_somebody_is_answers_the_row_and_names_them(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    await busy_chat(client, db_session, world)
    people = (await view(client, world, "author", "chat/1/?tab=people")).text
    rows = re.findall(r'data-testid="person-row" data-speaker="(\d+)"', people)
    assert len(rows) == 2 and people.count('data-testid="person-unmapped"') == 1 and "Staff" in people
    dana = rows[0]
    answer = await submit(
        client, world, "author", f"chat/1/people/{dana}/", htmx=True, target="n:Dana Wong (Harbour Ltd)"
    )
    assert answer.status_code == 200 and "person-unmapped" not in answer.text and "person-saved" in answer.text
    assert json.loads(answer.headers["hx-trigger"]) == {
        "sp:chat-speaker": {"id": int(dana), "name": "Dana Wong (Harbour Ltd)"}
    }
    assert "Dana Wong (Harbour Ltd)" in item((await view(client, world, "author", "chat/1/")).text, 1)
    bad = await submit(client, world, "author", f"chat/1/people/{dana}/", htmx=True, target="u:abc")
    assert 'data-testid="person-error"' in bad.text and "hx-trigger" not in bad.headers
    found = await view(client, world, "author", "chat/1/people/choices/?q=dana")
    assert {"value": "n:dana", "label": "dana", "group": "new"} in found.json()
    page = (await view(client, world, "author", "chat/1/")).text
    assert "In reply to Dana Wong (Harbour Ltd)" in item(page, 3) and f'data-sp-reply-speaker="{dana}"' in item(page, 3)
    assert re.search(rf"\b{CLIENT}\b", page) is None, "the platform's own id of the person"


async def test_members_are_added_changed_and_removed_but_not_the_last_owner(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    await create_chat(client, world)

    async def post(op: str, who: str, **fields: str) -> int:
        row = await chat_row(db_session, world, 1)
        answer = await submit(
            client,
            world,
            "author",
            "chat/1/members/",
            op=op,
            user_id=world.user(who).id,
            lock_version=row.lock_version,
            **fields,
        )
        return answer.status_code

    assert 'data-testid="member-last-owner"' in (await view(client, world, "author", "chat/1/?tab=members")).text
    choices = (await view(client, world, "author", "chat/1/members/choices/?q=")).json()
    assert world.user("member").id in {c["id"] for c in choices}
    assert world.user("author").id not in {c["id"] for c in choices}
    assert await post("add", "member") == 303
    assert (await view(client, world, "member", "chat/1/")).status_code == 200
    assert await post("add", "member") == 422
    assert await post("remove", "author") == 422, "the last owner stays"
    assert await post("role", "member", role="owner") == 303
    assert 'data-testid="member-last-owner"' not in (await view(client, world, "author", "chat/1/?tab=members")).text
    assert await post("role", "member", role="member") == 303
    assert await post("remove", "member") == 303
    assert (await view(client, world, "member", "chat/1/")).status_code == 404
    stale = await submit(
        client, world, "author", "chat/1/members/", op="add", user_id=world.user("member").id, lock_version=1
    )
    assert stale.status_code == 409 and 'data-testid="members-error"' in stale.text
    outsider = world.user("outsider")
    for chosen, kept in ((world.user("member"), True), (outsider, False)):
        again = await submit(
            client,
            world,
            "author",
            "chat/1/members/",
            op="add",
            user_id=chosen.id,
            role="owner",
            lock_version=1,
        )
        [value] = re.findall(r'name="user_id" value="(\d*)" :value', again.text)
        assert value == (str(chosen.id) if kept else ""), "what was chosen, unless they are not of the project"
        assert '<option value="owner" selected>' in again.text
        assert (outsider.display_name or outsider.login) not in again.text


@pytest.mark.serial
async def test_a_shorter_time_is_saved_only_after_saying_what_goes(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    await busy_chat(client, db_session, world)
    await db_session.execute(
        text("UPDATE conv.conversations SET access = 'members' WHERE project_id = :p"), {"p": world.project.id}
    )
    await db_session.commit()
    row = await chat_row(db_session, world, 1)
    fields = {
        "title": row.title,
        "access": row.access,
        "status": "active",
        "client_id": "",
        "lock_version": row.lock_version,
        "days": "3",
    }
    asked = await submit(client, world, "deleter", "chat/1/settings/", **fields)
    assert asked.status_code == 404, "not in the chat"
    asked = await submit(client, world, "admin", "chat/1/settings/", **fields)
    assert asked.status_code == 200 and 'data-testid="settings-expires"' in asked.text
    assert (await chat_row(db_session, world, 1)).conversation_retention_days is None
    asked = await submit(client, world, "admin", "chat/1/settings/", **{**fields, "days": "03"}, confirmed_days="5")
    assert 'data-testid="settings-expires"' in asked.text, "confirmed another time"
    saved = await submit(client, world, "admin", "chat/1/settings/", **{**fields, "days": "03"}, confirmed_days="03")
    assert saved.status_code == 303
    assert (await chat_row(db_session, world, 1)).conversation_retention_days == 3


@pytest.mark.serial
async def test_a_legal_hold_does_not_show_in_the_answer_to_a_shorter_time(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    await busy_chat(client, db_session, world)
    row = await chat_row(db_session, world, 1)
    row.access = "project"
    await db_session.commit()
    answers = {}
    for held in (False, True):
        row = await chat_row(db_session, world, 1)
        row.legal_hold = held
        await db_session.commit()
        fields = {"title": row.title, "access": "project", "status": "active", "days": "3"}
        for who in ("author", "deleter", "admin"):
            answer = await submit(client, world, who, "chat/1/settings/", **fields, lock_version=row.lock_version)
            shown = answer.status_code, 'data-testid="settings-expires"' in answer.text
            answers[held, who] = shown
            if who != "admin":
                assert "legal hold" not in answer.text.lower(), (held, who)
        assert ('data-testid="settings-held"' in answer.text) is held, "administrators are told"
    for who in ("author", "deleter", "admin"):
        assert answers[False, who] == answers[True, who], who
    assert answers[True, "admin"] == (200, True)


async def test_settings_show_what_was_wrong(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    await create_chat(client, world)
    row = await chat_row(db_session, world, 1)
    fields = {"title": "", "access": "members", "status": "active", "client_id": "", "days": "soon"}
    wrong = await submit(client, world, "author", "chat/1/settings/", **fields, lock_version=row.lock_version)
    assert wrong.status_code == 422 and 'value="soon"' in wrong.text
    assert 'data-testid="settings-error-title"' in wrong.text and 'data-testid="settings-error-days"' in wrong.text
    stale = await submit(
        client, world, "author", "chat/1/settings/", **{**fields, "title": "New", "days": ""}, lock_version=99
    )
    assert stale.status_code == 409 and 'data-testid="settings-error-form"' in stale.text
    huge = await submit(client, world, "author", "chat/1/settings/", **{**fields, "days": "9" * 5000}, lock_version=1)
    assert huge.status_code == 422 and 'data-testid="settings-error-days"' in huge.text
    assert 'data-testid="sidebar-project-conversations"' in huge.text, "the answer is a whole page"


async def test_a_legal_hold_is_for_who_manages_the_project(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    await create_chat(client, world, members=["manager"], access="project")
    assert (await submit(client, world, "author", "chat/1/legal-hold/", held="1")).status_code == 403
    assert (await submit(client, world, "manager", "chat/1/legal-hold/", held="1")).status_code == 303
    held = await db_session.scalar(
        select(Conversation.legal_hold)
        .where(Conversation.project_id == world.project.id)
        .execution_options(populate_existing=True)
    )
    assert held is True
    assert 'data-testid="chat-held"' not in (await view(client, world, "member", "chat/1/")).text
    assert (await submit(client, world, "manager", "chat/1/legal-hold/", held="0")).status_code == 303
