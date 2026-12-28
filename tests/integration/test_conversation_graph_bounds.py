"""Chat and client edges under a window, a limit and growth: what a cut read says is still true.

The rows of a read are cut by the window and by the limit; an edge worked out from several of them
(``requested_in`` of a request linked by hand, ``client_of``) and a client's ``degree`` must not
change their meaning with the cut.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import ACCESS_PROJECT, KIND_CHAT, Conversation
from specivo.core.exceptions import NotFoundError
from specivo.models.client import Client, ClientProject
from specivo.models.issue import Issue
from specivo.models.passage_link import PassageLink
from specivo.services.entity_link_nodes import HubReader
from specivo.services.entity_link_service import resolve_root
from specivo.testing.no_ai import AiGuard
from specivo.testing.sql_recorder import recorded_statements
from tests.integration.conversation_graph_world import (
    CLIENT_KEY,
    WORDS,
    Chat,
    build_graph_world,
    discussed,
    edges,
    graph,
    with_client,
)
from tests.integration.ingest_world import sent
from tests.integration.meeting_outcomes_world import meeting
from tests.integration.meeting_world import add_issue, call, forget_audit_throttle
from tests.integration.passage_link_helpers import link
from tests.integration.request_world import act, client_says, link_to, listed

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

BOTH = "discussed_in,requested_in"


@pytest.fixture
async def chat(client: AsyncClient, db_session: AsyncSession, no_ai_instance: AiGuard) -> Chat:
    await forget_audit_throttle()
    return await build_graph_world(client, db_session, "CVB", "Can you look today?")


def ago(days: int) -> datetime:
    return datetime.now(UTC) - timedelta(days=days)


async def dated(db: AsyncSession, issue_id: int, days: int) -> None:
    """The links of an issue that are there now were made *days* ago."""
    await db.execute(update(PassageLink).where(PassageLink.target_issue_id == issue_id).values(created_at=ago(days)))
    await db.commit()


async def older(db: AsyncSession, chat: Chat, issue: Issue) -> None:
    """The chat and the issue are 60 days old, so ``as_of`` shows both."""
    await db.execute(update(Issue).where(Issue.id == issue.id).values(created_at=ago(60)))
    await db.execute(update(Conversation).where(Conversation.id == chat.id).values(created_at=ago(60)))
    await db.commit()


async def made_from_request(client: AsyncClient, db: AsyncSession, chat: Chat) -> Issue:
    [request] = await listed(client, chat.world)
    made = await act(client, chat.world, "author", request, "issue", subject="Fix it", tracker_id=chat.world.tracker_id)
    assert made.status_code == 201, made.text
    number = int(made.json()["issue_ref"].rpartition("-")[2])
    found = await db.scalar(
        select(Issue).where(Issue.project_id == chat.world.project.id, Issue.sequence_number == number)
    )
    assert found is not None
    return found


async def open_chat(db: AsyncSession, chat: Chat, number: int, client_id: int | None = None) -> Conversation:
    """Another chat of the project, open to its members."""
    row = Conversation(
        project_id=chat.world.project.id,
        kind=KIND_CHAT,
        number=number,
        title=f"Other {number}",
        access=ACCESS_PROJECT,
        client_id=client_id,
    )
    db.add(row)
    await db.flush()
    return row


def kinds_of(read: dict) -> list[str]:
    return sorted(edge["kind"] for edge in edges(read, "discussed_in", "requested_in"))


async def test_a_later_link_does_not_date_the_request_again(
    client: AsyncClient, db_session: AsyncSession, chat: Chat
) -> None:
    issue = await made_from_request(client, db_session, chat)
    ref = chat.issue_ref(issue)
    await dated(db_session, issue.id, 30)
    assert (await link_to(client, db_session, chat.world, chat.source, 1, ref)).status_code == 201
    assert kinds_of(await graph(client, chat, "author", ref)) == ["discussed_in", "requested_in"]
    # The request was made into an issue before the window: only the later link is inside it.
    recent = await graph(client, chat, "author", ref, since=ago(10).isoformat())
    assert kinds_of(recent) == ["discussed_in"]


async def test_a_request_linked_by_hand_keeps_the_time_of_its_first_link(
    client: AsyncClient, db_session: AsyncSession, chat: Chat
) -> None:
    [request] = await listed(client, chat.world)
    issue = await add_issue(db_session, chat.world, "Known problem")
    ref = chat.issue_ref(issue)
    first = await link_to(client, db_session, chat.world, chat.source, request["first_number"], ref)
    assert first.status_code == 201, first.text
    await dated(db_session, issue.id, 30)
    assert (await link_to(client, db_session, chat.world, chat.source, 1, ref)).status_code == 201
    assert kinds_of(await graph(client, chat, "author", ref, since=ago(10).isoformat())) == ["discussed_in"]
    await older(db_session, chat, issue)
    then = await graph(client, chat, "author", ref, as_of=ago(20).isoformat())
    assert kinds_of(then) == ["discussed_in", "requested_in"]
    assert len({edge["at"] for edge in then["edges"]}) == 1


async def test_a_kind_that_was_not_asked_for_takes_no_place_under_the_limit(
    client: AsyncClient, db_session: AsyncSession, chat: Chat
) -> None:
    for number in range(4):
        await discussed(client, db_session, chat, f"Topic {number}")
    made = chat.issue_ref(await made_from_request(client, db_session, chat))
    read = await graph(client, chat, "author", chat.ref, kinds="requested_in", limit=2)
    assert [edge["source"] for edge in read["edges"]] == [made] and read["truncated"] is False
    cut = await graph(client, chat, "author", chat.ref, kinds=BOTH, limit=2)
    assert cut["truncated"] is True and len(cut["nodes"]) <= 3


async def test_a_clients_degree_counts_what_its_list_shows_at_that_time(
    client: AsyncClient, db_session: AsyncSession, chat: Chat
) -> None:
    await with_client(db_session, chat)
    issue = await discussed(client, db_session, chat)
    await dated(db_session, issue.id, 5)
    await older(db_session, chat, issue)
    for days, kinds in ((90, []), (30, ["with_client"]), (1, ["client_of", "with_client"])):
        read = await graph(client, chat, "author", f"client:{CLIENT_KEY}", as_of=ago(days).isoformat())
        assert sorted(edge["kind"] for edge in read["edges"]) == kinds, days
        assert read["root"]["degree"] == len(kinds), days


async def test_the_degrees_of_many_clients_take_the_statements_of_one(
    client: AsyncClient, db_session: AsyncSession, chat: Chat
) -> None:
    issue = await discussed(client, db_session, chat)
    ids = [(await with_client(db_session, chat)).id]
    for number in range(2, 8):
        row = Client(key=f"acme-{number}", name=f"ACME {number}", home_project_id=chat.world.project.id)
        db_session.add(row)
        await db_session.flush()
        db_session.add(ClientProject(client_id=row.id, project_id=chat.world.project.id, dedicated=False))
        held = await open_chat(db_session, chat, 100 + number, row.id)
        db_session.add(
            PassageLink(conversation_id=held.id, excerpt_id=number, link_type="discussed", target_issue_id=issue.id)
        )
        ids.append(row.id)
    await db_session.commit()

    async def degrees(client_ids: list[int]) -> tuple[dict[int, int], int]:
        reader, kinds = chat.world.user("author"), {"client_of", "with_client"}
        for _warm in range(2):
            with recorded_statements(db_session) as statements:
                counts = await HubReader(db_session, reader).clients.degrees(client_ids, kinds)
        return counts, len(statements)

    one, few = await degrees(ids[:1])
    every, many = await degrees(ids)
    # Each has its own chat and the one issue.
    assert one == {ids[0]: 2} and every == dict.fromkeys(ids, 2)
    assert many == few


async def test_a_hidden_client_takes_the_statements_of_a_missing_one(
    client: AsyncClient, db_session: AsyncSession, chat: Chat
) -> None:
    await with_client(db_session, chat)
    reader = chat.world.user("other_member")

    async def refused(ref: str) -> list[str]:
        for _warm in range(2):
            with recorded_statements(db_session) as statements, pytest.raises(NotFoundError):
                await resolve_root(db_session, reader, ref, hubs=True)
        return list(statements)

    assert await refused(f"client:{CLIENT_KEY}") == await refused("client:nobody")


async def test_words_are_quoted_only_under_the_chat_they_were_said_in(
    client: AsyncClient, db_session: AsyncSession, chat: Chat
) -> None:
    """A link row whose excerpt is of another chat (a bad restore) shows nothing of it."""
    issue = await discussed(client, db_session, chat)
    other = await open_chat(db_session, chat, 50)
    excerpt = await db_session.scalar(select(PassageLink.excerpt_id).where(PassageLink.target_issue_id == issue.id))
    assert excerpt is not None
    db_session.add(
        PassageLink(conversation_id=other.id, excerpt_id=excerpt, link_type="action_for", target_issue_id=issue.id)
    )
    await db_session.commit()
    ref = chat.issue_ref(issue)
    # The author may open the other chat, so only the check on the words keeps them out.
    await graph(client, chat, "author", f"chat:{chat.world.project.key}/50")
    [edge] = edges(await graph(client, chat, "author", ref), "discussed_in")
    assert (edge["target"], edge["quote"]) == (chat.ref, WORDS)
    quotes = await call(client, chat.world, "author", "GET", f"/api/v1/issues/{ref}/conversation-quotes/")
    assert [quote["ref"] for quote in quotes.json()["items"]] == [chat.ref]


async def test_a_long_quote_of_several_messages_is_cut(
    client: AsyncClient, db_session: AsyncSession, chat: Chat
) -> None:
    await sent(client, chat.world, chat.source, client_says("m3", 3, text="The report is empty too. " * 30))
    issue = await made_from_request(client, db_session, chat)
    [edge] = edges(await graph(client, chat, "author", chat.issue_ref(issue)), "requested_in")
    assert "p2" in edge["excerpt"] and "3" in edge["excerpt"]
    assert "Can you look today?" in edge["quote"] and "The report is empty too." in edge["quote"]
    assert len(edge["quote"]) <= 310


async def test_pages_of_quotes_join_up_across_both_kinds(
    client: AsyncClient, db_session: AsyncSession, chat: Chat
) -> None:
    issue = await discussed(client, db_session, chat)
    ref = chat.issue_ref(issue)
    # The same message twice: two quotes of one time.
    excerpt = await db_session.scalar(select(PassageLink.excerpt_id).where(PassageLink.target_issue_id == issue.id))
    assert excerpt is not None
    db_session.add(
        PassageLink(conversation_id=chat.id, excerpt_id=excerpt, link_type="action_for", target_issue_id=issue.id)
    )
    await db_session.commit()
    assert (await link_to(client, db_session, chat.world, chat.source, 2, ref)).status_code == 201
    number = await meeting(client, chat.world, restricted=False)
    for part in (1, 2):
        made = await link(client, chat.world, "author", number, None, ref, parts=[{"from": part}])
        assert made.status_code == 201, made.text
    path = f"/api/v1/issues/{ref}/conversation-quotes/"

    async def page(**params: int) -> list[dict]:
        body = (await call(client, chat.world, "author", "GET", path, params=params)).json()
        assert body["total_count"] == 5
        return body["items"]

    whole = await page()
    assert len({quote["link_id"] for quote in whole}) == 5
    assert await page(limit=2) + await page(limit=2, offset=2) + await page(limit=2, offset=4) == whole
