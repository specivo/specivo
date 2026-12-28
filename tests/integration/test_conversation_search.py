"""Searching what was said: scopes, filters, paging and totals, and who sees what, over REST and MCP."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import Conversation, ConversationMember
from specivo.conversations.models.passage import Speaker
from specivo.mcp.tools import _search
from specivo.models.client import ClientProject
from specivo.models.meeting import ExternalParticipant
from specivo.models.project import EnabledModule
from specivo.models.role import Role
from specivo.schemas.search import SearchSourceType
from specivo.services import acting_principal, search_passages, search_unified
from specivo.services.embedding_service import EmbeddingService
from specivo.services.permission_service import clear_role_cache
from specivo.services.search_passages import parse_filters
from specivo.testing.no_ai import AiGuard
from specivo.testing.sql_recorder import recorded_statements
from tests.integration.browser_session import browser_headers
from tests.integration.chat_people_world import link, map_to, own_accounts, unlink
from tests.integration.client_world import CLIENTS
from tests.integration.conversation_search_world import NOW, ask, found, meeting_with, open_chat, refs, said, write
from tests.integration.ingest_world import build_ingest_world, chat_url, conversation_of
from tests.integration.meeting_world import World, add_issue, call, forget_audit_throttle

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

WORD = "harbour"
SAM = {"external_user_id": "777", "display_name": "Sam Lee"}
SECOND = "-1002003005"


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    await forget_audit_throttle()
    return await build_ingest_world(db_session, "CSR")


@pytest.fixture
async def source(client: AsyncClient, world: World, db_session: AsyncSession) -> dict:
    """A chat only ``author`` (and administrators) may open."""
    return await open_chat(client, db_session, world)


def meeting(world: World, number: int, passage: int = 1) -> str:
    return f"meeting:{world.project.key}/{number}#p{passage}"


def message_ref(world: World, number: int, passage: int, project: str | None = None) -> str:
    return f"chat:{project or world.project.key}/{number}#p{passage}"


async def _number(db: AsyncSession, source: dict, chat_id: str | None = None) -> int:
    row = await conversation_of(db, source, *([chat_id] if chat_id else []))
    assert row is not None
    return row.number


async def _add_member(db: AsyncSession, source: dict, user_id: int) -> None:
    """Somebody more may open the source's first chat."""
    row = await conversation_of(db, source)
    assert row is not None
    db.add(ConversationMember(conversation_id=row.id, user_id=user_id, role="member", origin="person"))
    await db.commit()


# ---------------------------------------------------------------------------
# Scopes, rows, totals
# ---------------------------------------------------------------------------


async def test_all_finds_what_was_said_and_what_was_written(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession, no_ai_instance: AiGuard
) -> None:
    number = await meeting_with(client, world, ("Alex Kim", "Good morning."), ("Priya Nair", f"The {WORD} is closed."))
    await write(client, world, source, said("1", f"Is the {WORD} <b>open</b>?"), said("2", "Nothing here", minute=20))
    chat_ref = message_ref(world, await _number(db_session, source), 1)
    meeting_ref = meeting(world, number, 2)

    for mode in ("keyword", "hybrid", "semantic"):
        assert await refs(client, world, "author", WORD, mode=mode) == (
            {chat_ref, meeting_ref} if mode != "semantic" else set()
        )
    for params, expected in (
        ({"scope": "conversations"}, {chat_ref, meeting_ref}),
        ({"scope": "meetings"}, {meeting_ref}),
        ({"scope": "chats"}, {chat_ref}),
        ({"kind": "chat"}, {chat_ref}),
        ({"kind": "meeting"}, {meeting_ref}),
        ({"scope": "chats", "kind": "meeting"}, set()),
        ({"scope": "issues"}, set()),
        ({"project_key": world.project.key}, {chat_ref, meeting_ref}),
    ):
        assert await refs(client, world, "author", WORD, **params) == expected, params

    body = await found(client, world, "author", WORD)
    by_ref = {item["ref"]: item for item in body["items"]}
    said_row, written = by_ref[meeting_ref], by_ref[chat_ref]
    assert (said_row["title"], said_row["kind"], said_row["speaker"]) == ("Weekly planning", "meeting", "Priya Nair")
    assert (written["title"], written["kind"], written["speaker"]) == ("Harbour group", "chat", "Dana Wong")
    assert datetime.fromisoformat(written["occurred_at"]) == NOW
    assert "<mark>" in written["snippet"] and "<b>" not in written["snippet"]
    assert "pinned" not in written
    no_ai_instance.assert_none()


async def test_core_and_passages_page_as_one_list(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    issue = await add_issue(db_session, world, WORD)
    await EmbeddingService().index_source(db_session, SearchSourceType.ISSUE, issue.id)
    await write(client, world, source, *(said(str(n), f"{WORD} {n}", minute=10 * n) for n in range(5)))
    for mode in ("keyword", "hybrid"):
        whole = await found(client, world, "author", WORD, mode=mode, limit=50)
        assert whole["total_count"] == 6, mode
        names = [item["ref"] or item["title"] for item in whole["items"]]
        assert len(set(names)) == 6
        paged = []
        for offset in range(0, 8, 2):
            page = await found(client, world, "author", WORD, mode=mode, limit=2, offset=offset)
            assert page["total_count"] == 6
            paged += [item["ref"] or item["title"] for item in page["items"]]
        assert paged == names, mode


async def test_an_issue_named_by_its_key_stays_first(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    issue = await add_issue(db_session, world, "crane")
    key = f"{world.project.key}-{issue.sequence_number}"
    await write(client, world, source, said("1", f"See {key}, {key} and {key}"))
    for mode in ("keyword", "hybrid"):
        body = await found(client, world, "author", key, mode=mode)
        kinds = [item["result_type"] for item in body["items"]]
        assert kinds[0] == "issue" and kinds.count("passage") == 1, mode


async def test_without_dates_only_twelve_months_are_searched_and_the_answer_says_so(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    old = NOW - timedelta(days=548)
    await write(client, world, source, said("1", f"Old {WORD}", at=old), said("2", f"New {WORD}"))
    number = await _number(db_session, source)
    old_ref, new_ref = message_ref(world, number, 1), message_ref(world, number, 2)
    body = await found(client, world, "author", WORD)
    assert body["window"] == "12m" and [item["ref"] for item in body["items"]] == [new_ref]
    assert (await found(client, world, "author", WORD, scope="issues"))["window"] is None
    day = (old - timedelta(days=1)).date().isoformat()
    body = await found(client, world, "author", WORD, date_from=day)
    assert body["window"] is None and {item["ref"] for item in body["items"]} == {old_ref, new_ref}
    assert await refs(client, world, "author", WORD, date_to=NOW.date().isoformat()) == {old_ref, new_ref}
    assert await refs(client, world, "author", WORD, date_to=old.date().isoformat()) == {old_ref}


# ---------------------------------------------------------------------------
# Filters
# ---------------------------------------------------------------------------


async def test_a_date_is_the_readers_day_and_an_end_date_is_included(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    world.user("author").timezone = "Asia/Bangkok"
    await db_session.commit()
    evening = NOW.replace(hour=18)  # already the next day in Bangkok
    await write(client, world, source, said("1", WORD), said("2", WORD, at=evening))
    number = await _number(db_session, source)
    noon, late = message_ref(world, number, 1), message_ref(world, number, 2)
    today, tomorrow = NOW.date().isoformat(), (NOW + timedelta(days=1)).date().isoformat()
    for params, expected in (
        ({"date_from": today, "date_to": today}, {noon}),
        ({"date_from": tomorrow}, {late}),
        ({"date_to": tomorrow}, {noon, late}),
        ({"date_from": evening.isoformat()}, {late}),
        ({"date_to": evening.isoformat()}, {noon}),
    ):
        assert await refs(client, world, "author", WORD, **params) == expected, params


async def test_speaker_is_a_login_a_name_or_me_as_linked_now(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    await write(
        client,
        world,
        source,
        said("1", f"{WORD} one"),
        said("2", f"{WORD} two", minute=1, sender=SAM),
    )
    number = await _number(db_session, source)
    dana, sam = message_ref(world, number, 1), message_ref(world, number, 2)
    author = world.user("author")
    assert await refs(client, world, "author", WORD, speaker="dana  WONG") == {dana}
    assert await refs(client, world, "author", WORD, speaker="Sam Lee") == {sam}
    assert await refs(client, world, "author", WORD, speaker="Nobody") == set()
    for name in ("me", author.login):
        assert await refs(client, world, "author", WORD, speaker=name) == set()

    await link(client, world, source, "777", "author")
    await _add_member(db_session, source, world.user("agent_for_author").id)
    for who in ("author", "agent_for_author"):
        for name in ("me", author.login):
            assert await refs(client, world, who, WORD, speaker=name) == {sam}, (who, name)
    assert await refs(client, world, "admin", WORD, speaker="me") == set()

    [account] = await own_accounts(client, world, "author")
    assert await unlink(client, world, "author", account["id"]) in (200, 204)
    await write(client, world, source, said("3", f"{WORD} three", at=datetime.now(UTC), sender=SAM))
    # What was written while the account was theirs stays theirs; what came after is not.
    assert await refs(client, world, "author", WORD, speaker="me") == {sam}


async def test_speaker_finds_a_mapped_label_by_the_name_that_is_shown(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await meeting_with(client, world, ("Speaker 1", WORD), ("Speaker 2", WORD))
    listed = (await call(client, world, "author", "GET", f"{world.base}{number}/passages/")).json()["items"]
    user = world.user("member")
    await db_session.execute(update(Speaker).where(Speaker.id == listed[0]["speaker_id"]).values(user_id=user.id))
    user.display_name = "Dana  Wong-Hale"
    await db_session.commit()
    (row,) = (await found(client, world, "author", WORD, speaker="dana wong-hale"))["items"]
    assert (row["ref"], row["speaker"]) == (meeting(world, number, 1), user.display_name)


async def test_a_name_with_a_nul_is_no_error(client: AsyncClient, world: World, source: dict) -> None:
    for field in ("speaker", "client"):
        assert await refs(client, world, "author", WORD, **{field: "a\x00b"}) == set()


async def test_what_is_hidden_is_looked_up_like_what_does_not_exist(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same statements, and no embedding of the query: the time an answer takes tells nothing."""
    made = await _client_of_both_chats(client, world, source, db_session)
    await write(client, world, source, said("5", WORD, sender=SAM))
    hidden_chat = message_ref(world, await _number(db_session, source), 1).split("#")[0]
    # What the reader may open must not be empty, or no filter would be looked at.
    await meeting_with(client, world, ("Alex", WORD))
    asked: list[str] = []

    async def embedded(_session: AsyncSession, query: str) -> tuple[None, None]:
        asked.append(query)
        return None, None

    monkeypatch.setattr(search_passages, "_query_vector", embedded)
    key = world.project.key

    async def statements(who: str, **params: str) -> list[str]:
        await found(client, world, who, WORD, mode="semantic", **params)  # fills the caches
        with recorded_statements(db_session) as run:
            body = await found(client, world, who, WORD, mode="semantic", **params)
        assert (body["items"], body["total_count"]) == ([], 0)
        return list(run)

    for who, field, hidden, unknown in (
        ("member", "speaker", "Sam Lee", "Sam Nobody"),
        ("member", "conversation", hidden_chat, f"chat:{key}/999"),
        ("other_member", "conversation", hidden_chat, "chat:NOPE/1"),
        ("other_member", "client", made["key"], "nobody"),
    ):
        same = await statements(who, **{field: hidden}), await statements(who, **{field: unknown})
        assert same[0] == same[1], (who, field)
    assert asked == []


async def test_speaker_finds_an_external_participant_by_name(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    await write(client, world, source, said("1", f"{WORD} one"), said("2", f"{WORD} two", minute=1, sender=SAM))
    resp = await map_to(client, db_session, world, source, "777", external_name="Samantha Lee")
    assert resp.status_code == 200, resp.text
    sam = message_ref(world, await _number(db_session, source), 2)
    assert await refs(client, world, "author", WORD, speaker="samantha lee") == {sam}


async def _client_of_both_chats(client: AsyncClient, world: World, source: dict, db: AsyncSession) -> dict:
    """A client whose chat is the source's first one; a second chat without a client. Both say the word."""
    role = await db.scalar(select(Role).where(Role.name == f"{world.prefix} Editor"))
    assert role is not None
    role.permissions = [*role.permissions, "manage_clients"]
    await db.commit()
    clear_role_cache(db)
    body = {"name": "Harbour Lines", "projects": [{"key": world.project.key}]}
    made = await call(client, world, "author", "POST", CLIENTS, json=body)
    assert made.status_code == 201, made.text
    await open_chat(client, db, world, SECOND, source)
    await write(client, world, source, said("1", f"{WORD} one"))
    row = await conversation_of(db, source, SECOND)
    first = await conversation_of(db, source)
    assert row is not None and first is not None
    sent = await call(
        client, world, "bot", "POST", chat_url(source, "events/", SECOND), json={"events": [said("1", WORD)]}
    )
    assert sent.status_code == 200, sent.text
    await db.execute(update(Conversation).where(Conversation.id == first.id).values(client_id=made.json()["id"]))
    await db.commit()
    return made.json()


async def test_client_counts_only_where_it_is_linked_and_seen(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    made = await _client_of_both_chats(client, world, source, db_session)
    first = message_ref(world, await _number(db_session, source), 1)
    assert len(await refs(client, world, "author", WORD)) == 2
    assert await refs(client, world, "author", WORD, client=made["key"].upper()) == {first}
    unknown = (await ask(client, world, "author", WORD, client="nobody")).json()
    assert (unknown["items"], unknown["total_count"]) == ([], 0)
    # An account that may not open the client gets the answer of a client nobody has.
    hidden = (await ask(client, world, "other_member", WORD, client=made["key"])).json()
    nobody = (await ask(client, world, "other_member", WORD, client="nobody")).json()
    assert {**hidden, "query": ""} == {**nobody, "query": ""}

    # The client moves to another project: the chat still names it, and counts for it no more.
    await db_session.execute(
        update(ClientProject).where(ClientProject.client_id == made["id"]).values(project_id=world.other.id)
    )
    await db_session.commit()
    assert await refs(client, world, "author", WORD, client=made["key"]) == set()
    assert await refs(client, world, "admin", WORD, client=made["key"]) == set()


async def _person(db: AsyncSession, project_id: int, name: str, client_id: int | None) -> int:
    person = ExternalParticipant(project_id=project_id, name=name, client_id=client_id)
    db.add(person)
    await db.commit()
    return person.id


async def test_client_finds_the_meetings_its_people_took_part_in(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    made = await _client_of_both_chats(client, world, source, db_session)
    project_id = world.project.id
    dana = await _person(db_session, project_id, "Dana Wong", made["id"])
    omar = await _person(db_session, project_id, "Omar Haddad", None)
    listed = await meeting_with(client, world, ("A", WORD), participants=[{"external_participant_id": dana}])
    await meeting_with(client, world, ("A", WORD), participants=[{"external_participant_id": omar}])
    spoke = await meeting_with(client, world, ("Speaker 1", WORD))
    rows = (await call(client, world, "author", "GET", f"{world.base}{spoke}/passages/")).json()["items"]
    await db_session.execute(
        update(Speaker).where(Speaker.id == rows[0]["speaker_id"]).values(external_participant_id=dana)
    )
    # Only the author may open this one, which also lists her.
    closed = await meeting_with(
        client, world, ("A", WORD), participants=[{"external_participant_id": dana}], visibility="participants"
    )
    # A chat of nobody's stays out though she writes in it.
    second = await conversation_of(db_session, source, SECOND)
    assert second is not None
    await db_session.execute(
        update(Speaker).where(Speaker.conversation_id == second.id).values(external_participant_id=dana)
    )
    await db_session.commit()

    everyones = {meeting(world, listed), meeting(world, spoke)}
    chat = message_ref(world, await _number(db_session, source), 1)
    key = made["key"]
    assert await refs(client, world, "author", WORD, client=key) == {*everyones, meeting(world, closed), chat}
    assert await refs(client, world, "author", WORD, client=key, kind="chat") == {chat}
    author = world.user("author")
    with acting_principal.signed_in(author.id):
        request = search_unified.SearchRequest(WORD, passages=parse_filters(client=key, kind="chat"))
        assert (await search_unified.search(db_session, author, request)).type_counts == {"chats": 1, "all": 1}
    # ``agent`` works for ``member``: it finds no more than that person.
    for who in ("member", "agent"):
        assert await refs(client, world, who, WORD, client=key) == everyones, who
    # Nobody who reads no meetings, or none of this project, finds one by its client.
    for who in ("issues_only", "other_member", "outsider"):
        assert await refs(client, world, who, WORD, client=key) == set(), who

    # Linked to another project only: its people here count for it no more.
    await db_session.execute(
        update(ClientProject).where(ClientProject.client_id == made["id"]).values(project_id=world.other.id)
    )
    await db_session.commit()
    assert await refs(client, world, "admin", WORD, client=key) == set()


async def test_one_conversation_and_one_thread(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    topic = {"external_id": "77", "title": "Never shown"}
    number = await meeting_with(client, world, ("Alex", f"{WORD} plan"))
    await write(client, world, source, said("1", f"{WORD} one"), said("2", f"{WORD} two", thread=topic))
    chat = await _number(db_session, source)
    key = world.project.key
    chat_refs = {message_ref(world, chat, 1), message_ref(world, chat, 2)}
    assert await refs(client, world, "author", WORD, conversation=f"chat:{key}/{chat}") == chat_refs
    assert await refs(client, world, "author", WORD, conversation=f"MEETING:{key.lower()}/{number}") == {
        meeting(world, number)
    }
    assert await refs(client, world, "author", WORD, conversation=f"chat:{key}/999") == set()
    assert await refs(client, world, "author", WORD, conversation="chat:NOPE/1") == set()
    body = await found(client, world, "author", "two", scope="chats")
    thread = body["items"][0]["thread"]
    assert thread is not None and "Never shown" not in str(body)
    assert await refs(client, world, "author", WORD, thread=thread) == {message_ref(world, chat, 2)}


@pytest.mark.parametrize(
    ("params", "field"),
    [
        ({"conversation": "issue:CSR-1"}, "conversation"),
        ({"conversation": "nonsense"}, "conversation"),
        ({"date_from": "yesterday"}, "date_from"),
        ({"date_from": "2026-12-03", "date_to": "2026-12-01"}, "date_from"),
        ({"speaker": "me", "scope": "issues"}, "speaker"),
        ({"speaker": "me", "status_id": 1}, "speaker"),
        ({"scope": "chats", "tag": "blue"}, "scope"),
        ({"kind": "email"}, "kind"),
    ],
)
async def test_filters_that_cannot_be_are_refused(client: AsyncClient, world: World, params: dict, field: str) -> None:
    resp = await ask(client, world, "author", WORD, **params)
    assert resp.status_code == 422, resp.text
    assert field in resp.text


# ---------------------------------------------------------------------------
# Who sees what
# ---------------------------------------------------------------------------


async def test_a_chat_of_its_members_shows_nothing_of_itself_to_others(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    await open_chat(client, db_session, world, SECOND, source, access="project")
    for chat_id, words in ((None, f"{WORD} in private"), (SECOND, f"{WORD} for everybody")):
        url = chat_url(source, "events/", *([chat_id] if chat_id else []))
        events = {"events": [said("1", words, sender=SAM)]}
        resp = await call(client, world, "bot", "POST", url, json=events)
        assert resp.status_code == 200, resp.text
    private = message_ref(world, await _number(db_session, source), 1)
    open_ref = message_ref(world, await _number(db_session, source, SECOND), 1)

    # Both agents are members of the private chat; the person ``agent`` works for is not.
    for agent in ("agent", "agent_for_author"):
        await _add_member(db_session, source, world.user(agent).id)
    insiders = ("author", "admin", "agent_for_author")
    outsiders = ("member", "participant", "manager", "agent")
    nobody = ("outsider", "other_member", "issues_only", "scoped")
    for mode in ("keyword", "hybrid"):
        for who in insiders:
            assert await refs(client, world, who, WORD, mode=mode) == {private, open_ref}, who
        for who in (*outsiders, *nobody):
            expected = {open_ref} if who in outsiders else set()
            body = await found(client, world, who, WORD, mode=mode)
            assert {item["ref"] for item in body["items"]} == expected, who
            assert body["total_count"] == len(expected), who
            assert "private" not in str(body), who
    for who, count in (("author", 2), ("member", 1), ("outsider", 0)):
        user = world.user(who)
        with acting_principal.signed_in(user.id):
            page = await search_unified.search(db_session, user, search_unified.SearchRequest(WORD))
        assert (page.total, page.type_counts["chats"], page.type_counts["all"]) == (count,) * 3, who
    # Asking for the chat itself says no more than asking for one that does not exist.
    for who in (*outsiders, *nobody):
        body = await found(client, world, who, WORD, conversation=private.split("#")[0])
        assert (body["items"], body["total_count"]) == ([], 0), who


async def test_an_agent_that_works_for_nobody_reads_what_it_was_granted(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    await write(client, world, source, said("1", WORD))
    robot = world.user("stranger_bot")
    await _add_member(db_session, source, robot.id)
    assert await refs(client, world, "stranger_bot", WORD) == set()  # its role reads no conversations
    viewer = await db_session.scalar(select(Role).where(Role.name == f"{world.prefix} Bot"))
    assert viewer is not None
    viewer.permissions = [*viewer.permissions, "view_conversations"]
    await db_session.commit()
    clear_role_cache(db_session)
    assert len(await refs(client, world, "stranger_bot", WORD)) == 1
    assert await refs(client, world, "bot", WORD) == set()  # the same role, and no member of the chat


async def test_a_module_that_is_off_hides_its_conversations(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    number = await meeting_with(client, world, ("Alex", WORD))
    await write(client, world, source, said("1", WORD))
    chat = message_ref(world, await _number(db_session, source), 1)
    for name, left in (("meetings", {chat}), ("conversations", set())):
        module = await db_session.scalar(
            select(EnabledModule).where(EnabledModule.project_id == world.project.id, EnabledModule.name == name)
        )
        await db_session.delete(module)
        await db_session.commit()
        clear_role_cache(db_session)
        for who in ("author", "admin"):
            assert await refs(client, world, who, WORD) == left, (who, name)
    assert number


async def test_no_embedder_and_few_statements(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession, no_ai_instance: AiGuard
) -> None:
    for minute in range(0, 60, 10):
        await write(client, world, source, said(str(minute), f"{WORD} {minute}", minute=minute))
    with recorded_statements(db_session) as few:
        await found(client, world, "author", WORD, mode="hybrid", limit=1)
    with recorded_statements(db_session) as many:
        await found(client, world, "author", WORD, mode="hybrid", limit=50)
    assert len(many) <= len(few)
    no_ai_instance.assert_none()


# ---------------------------------------------------------------------------
# MCP and the search page
# ---------------------------------------------------------------------------


async def test_the_mcp_tool_prints_ref_time_and_speaker(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    await write(client, world, source, said("1", f"The {WORD}\nCONTENT is late", sender=SAM))
    ref = message_ref(world, await _number(db_session, source), 1)
    author, member = world.user("author"), world.user("member")
    author.timezone = "Asia/Bangkok"  # the tool's times are UTC all the same
    with acting_principal.signed_in(author.id):
        out = await _search(db_session, author, WORD, mode="keyword")
        assert f"  {ref} [{NOW:%Y-%m-%d %H:%M} Sam Lee] Harbour group\n" in out
        assert "last 12 months" in out and "(1 total)" in out
        since = parse_filters(date_from=NOW.date().isoformat())
        dated = await _search(db_session, author, WORD, mode="keyword", passages=since)
        assert ref in dated and "last 12 months" not in dated
        none = await _search(db_session, author, WORD, mode="keyword", passages=parse_filters(kind="meeting"))
        assert ref not in none
    with acting_principal.signed_in(member.id):
        hidden = await _search(db_session, member, WORD, mode="keyword")
        assert ref not in hidden and "Harbour group" not in hidden and "last 12 months" not in hidden


async def test_the_search_page_shows_passages(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    number = await meeting_with(client, world, ("Priya Nair", f"The {WORD} is closed."))
    await write(client, world, source, said("1", f"Is the {WORD} open?"))
    headers = await browser_headers(client, world.user("author").login)
    page = await client.get("/search/", params={"q": WORD, "mode": "keyword"}, headers=headers)
    assert page.status_code == 200
    assert f"/projects/{world.project.key}/meetings/{number}/#p1" in page.text
    assert "Harbour group" in page.text and "Dana Wong" in page.text and "Priya Nair" in page.text
    headers = await browser_headers(client, world.user("member").login)
    page = await client.get("/search/", params={"q": WORD, "mode": "keyword"}, headers=headers)
    assert "Dana Wong" not in page.text


async def test_an_anonymous_visitor_finds_no_passage(
    client: AsyncClient, world: World, source: dict, db_session: AsyncSession
) -> None:
    world.project.is_public = True
    await db_session.commit()
    await write(client, world, source, said("1", WORD))
    resp = await call(client, world, None, "GET", "/api/v1/search/", params={"q": WORD})
    assert resp.status_code in (200, 401)
    assert "Dana Wong" not in resp.text


def test_now_is_recent() -> None:
    assert datetime.now(UTC) - NOW < timedelta(days=4)
