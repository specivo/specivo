"""Chats and clients in the link graph: each edge kind, and what a reader who may not open the chat gets.

The readers outside see the issue, so an empty answer is about the chat; each
of their reads is compared with that of somebody inside.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.passage import REDACTED_PLACEHOLDER
from specivo.mcp.tools.links import _get_links
from specivo.models.client import ClientProject
from specivo.models.member import Member, MemberRole
from specivo.models.passage_link import PassageLink
from specivo.models.role import Role
from specivo.services.conversation_urls import chat_url_of_ref
from specivo.services.entity_link_query import find_path
from specivo.services.entity_link_service import resolve_root
from specivo.testing.no_ai import AiGuard
from tests.integration.browser_session import browser_headers
from tests.integration.conversation_graph_world import (
    CLIENT_KEY,
    CLIENT_NAME,
    INSIDE,
    OUTSIDE,
    TITLE,
    WORDS,
    Chat,
    assert_silent,
    build_graph_world,
    discussed,
    edges,
    graph,
    links,
    people_on,
    with_client,
)
from tests.integration.ingest_world import sent
from tests.integration.meeting_world import add_issue, forget_audit_throttle, join
from tests.integration.request_world import act, in_chat, link_to, listed, staff_says

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]


@pytest.fixture
async def chat(client: AsyncClient, db_session: AsyncSession, no_ai_instance: AiGuard) -> Chat:
    await forget_audit_throttle()
    return await build_graph_world(client, db_session, "CVG", "Can you look today?")


async def _excerpt(db: AsyncSession) -> int:
    """The excerpt of the link made last."""
    return (await db.scalars(select(PassageLink.excerpt_id).order_by(PassageLink.id.desc()).limit(1))).one()


async def test_an_issue_shows_the_chat_that_discussed_it_with_quote_and_anchor(
    client: AsyncClient, db_session: AsyncSession, chat: Chat
) -> None:
    issue = await discussed(client, db_session, chat)
    ref = chat.issue_ref(issue)
    for who in INSIDE:
        read = await graph(client, chat, who, ref)
        [edge] = edges(read, "discussed_in", "requested_in")
        assert (edge["kind"], edge["label"], edge["source"], edge["target"]) == (
            "discussed_in",
            "discussed",
            ref,
            chat.ref,
        )
        assert (edge["anchor"], edge["excerpt"], edge["quote"]) == (f"{chat.ref}#p1", "p1", WORDS)
        assert edge["id"].startswith("passage_link:") and edge["provenance"]["origin"] == "agent"
        [node] = [n for n in read["nodes"] if n["ref"] == chat.ref]
        assert (node["type"], node["title"], node["url"]) == ("conversation", TITLE, chat_url_of_ref(node["ref"]))
        assert node["date"] is not None


async def test_a_reader_outside_the_chat_gets_no_trace_of_it(
    client: AsyncClient, db_session: AsyncSession, chat: Chat
) -> None:
    issue = await discussed(client, db_session, chat)
    ref = chat.issue_ref(issue)
    inside = await graph(client, chat, "participant", ref, depth=2)
    for who in OUTSIDE:
        resp = await links(client, chat, who, ref, depth=2)
        assert resp.status_code == 200
        assert_silent(resp.text, chat, who)
        assert len(resp.json()["edges"]) < len(inside["edges"])
        assert resp.json()["truncated"] is False
        # The chat as a root answers like one that does not exist.
        hidden = await links(client, chat, who, chat.ref)
        missing = await links(client, chat, who, f"chat:{chat.world.project.key}/99")
        assert hidden.status_code == missing.status_code == 404
        assert hidden.text.replace(f"/{chat.number}'", "/99'") == missing.text


async def test_a_chat_root_lists_what_it_discussed(client: AsyncClient, db_session: AsyncSession, chat: Chat) -> None:
    issue = await discussed(client, db_session, chat)
    other = await discussed(client, db_session, chat, "Report", 2)
    read = await graph(client, chat, "author", chat.ref)
    assert {e["source"] for e in edges(read, "discussed_in")} == {chat.issue_ref(issue), chat.issue_ref(other)}
    # From an issue the chat is a leaf: its other topics come only when its kind is named.
    near = await graph(client, chat, "author", chat.issue_ref(issue), depth=2)
    assert chat.issue_ref(other) not in {n["ref"] for n in near["nodes"]}
    named = await graph(client, chat, "author", chat.issue_ref(issue), depth=2, kinds="discussed_in")
    assert chat.issue_ref(other) in {n["ref"] for n in named["nodes"]}


async def test_a_chat_stays_a_leaf_when_the_reader_asks_for_that(
    client: AsyncClient, db_session: AsyncSession, chat: Chat
) -> None:
    """The Graph tab names every kind it shows, and still wants the chat without its other issues."""
    issue = await discussed(client, db_session, chat)
    other = chat.issue_ref(await discussed(client, db_session, chat, "Report", 2))
    asked = {"depth": 2, "kinds": "discussed_in,requested_in,held_for,relation", "expand_chats": False}
    near = await graph(client, chat, "author", chat.issue_ref(issue), **asked)
    assert {n["ref"] for n in near["nodes"]} == {chat.ref}
    assert near["truncated"] is False
    # Suggestions are no named kinds either, for REST and for an agent.
    ref, reader = chat.issue_ref(issue), chat.world.user("author")
    assert other not in str(await graph(client, chat, "author", ref, depth=2, include_suggestions=True))
    assert other not in await _get_links(db_session, reader, ref, depth=2, include_suggestions=True)
    # As the start of the read the chat lists its links all the same.
    whole = await graph(client, chat, "author", chat.ref, **asked)
    assert other in {n["ref"] for n in whole["nodes"]}


async def test_a_chat_kept_as_a_leaf_still_shows_its_client(
    client: AsyncClient, db_session: AsyncSession, chat: Chat
) -> None:
    """The issue is of a project the client has nothing to do with, so only the chat leads to the client."""
    await with_client(db_session, chat)
    issue = await add_issue(db_session, chat.world, "Elsewhere")
    issue.project_id, issue.project_key = chat.world.other.id, chat.world.other.key
    role = await db_session.scalar(
        select(MemberRole.role_id)
        .join(Member, Member.id == MemberRole.member_id)
        .where(Member.user_id == chat.world.user("other_member").id)
    )
    await join(db_session, chat.world.user("author"), chat.world.other, await db_session.get_one(Role, role))
    ref = f"{chat.world.other.key}-{issue.sequence_number}"
    other = chat.issue_ref(await discussed(client, db_session, chat, "Report", 2))
    db_session.add(
        PassageLink(
            conversation_id=chat.id,
            excerpt_id=await _excerpt(db_session),
            link_type="discussed",
            target_issue_id=issue.id,
        )
    )
    await db_session.commit()
    kinds = "discussed_in,requested_in,with_client"
    read = await graph(client, chat, "author", ref, depth=2, kinds=kinds, expand_chats=False)
    assert {n["ref"] for n in read["nodes"]} == {chat.ref, f"client:{CLIENT_KEY}"}
    assert other not in str(read)
    without = await graph(client, chat, "author", ref, depth=2, kinds="discussed_in", expand_chats=False)
    assert {n["ref"] for n in without["nodes"]} == {chat.ref}


async def test_an_issue_made_from_a_request_was_requested_in_the_chat(
    client: AsyncClient, db_session: AsyncSession, chat: Chat
) -> None:
    [request] = await listed(client, chat.world)
    made = await act(client, chat.world, "author", request, "issue", subject="Fix it", tracker_id=chat.world.tracker_id)
    assert made.status_code == 201, made.text
    ref = made.json()["issue_ref"]
    [edge] = edges(await graph(client, chat, "author", ref), "requested_in", "discussed_in")
    assert (edge["kind"], edge["label"], edge["target"]) == ("requested_in", "linked", chat.ref)
    assert edge["quote"] == "Can you look today?"
    for who in OUTSIDE:
        assert "requested_in" not in (await links(client, chat, who, ref)).text


async def test_a_request_linked_to_an_issue_by_hand_adds_requested_in(
    client: AsyncClient, db_session: AsyncSession, chat: Chat
) -> None:
    [request] = await listed(client, chat.world)
    issue = await add_issue(db_session, chat.world, "Known problem")
    ref = chat.issue_ref(issue)
    linked = await link_to(client, db_session, chat.world, chat.source, request["first_number"], ref)
    assert linked.status_code == 201, linked.text
    found = edges(await graph(client, chat, "author", ref), "requested_in", "discussed_in")
    assert sorted((e["kind"], e["label"]) for e in found) == [("discussed_in", "discussed"), ("requested_in", "linked")]
    [live] = [e for e in found if e["kind"] == "requested_in"]
    assert live["id"] is None and live["provenance"] is None


async def test_a_redacted_message_is_quoted_as_the_placeholder(
    client: AsyncClient, db_session: AsyncSession, chat: Chat
) -> None:
    issue = await discussed(client, db_session, chat)
    path = await in_chat(db_session, chat.world, chat.source, "passages/1/redact/")
    # Only a person signed in redacts.
    done = await client.post(path, json={}, headers=await browser_headers(client, chat.world.user("author").login))
    assert done.status_code == 200, done.text
    [edge] = edges(await graph(client, chat, "author", chat.issue_ref(issue)), "discussed_in")
    assert edge["quote"] == REDACTED_PLACEHOLDER and WORDS not in str(edge)


async def test_a_client_lists_its_open_chats_and_its_issues(
    client: AsyncClient, db_session: AsyncSession, chat: Chat
) -> None:
    await with_client(db_session, chat)
    issue = await discussed(client, db_session, chat)
    unrelated = await add_issue(db_session, chat.world, "Unrelated")
    root = f"client:{CLIENT_KEY}"
    read = await graph(client, chat, "participant", root)
    assert read["root"]["title"] == CLIENT_NAME and read["root"]["degree"] == 2
    assert {(e["kind"], e["source"]) for e in read["edges"]} == {
        ("with_client", chat.ref),
        ("client_of", chat.issue_ref(issue)),
    }
    assert chat.issue_ref(unrelated) not in str(read)
    for who in OUTSIDE:
        seen = await graph(client, chat, who, root)
        assert (seen["root"]["degree"], seen["edges"]) == (0, []), who
        assert_silent(str(seen), chat, who)
    # The client is unknown to who may see none of its projects, exactly like one that does not exist.
    hidden, missing = [await links(client, chat, "other_member", ref) for ref in (root, "client:nobody")]
    assert hidden.status_code == missing.status_code == 404
    assert hidden.text.replace(CLIENT_KEY, "nobody") == missing.text


async def test_a_dedicated_project_makes_every_issue_the_clients(
    client: AsyncClient, db_session: AsyncSession, chat: Chat
) -> None:
    await with_client(db_session, chat, dedicated=True)
    issue = await add_issue(db_session, chat.world, "Any issue")
    private = await add_issue(db_session, chat.world, "Private", private_by="author")
    ref = chat.issue_ref(issue)
    for who in ("participant", "member"):
        [edge] = edges(await graph(client, chat, who, ref, kinds="client_of"), "client_of")
        assert (edge["source"], edge["target"]) == (ref, f"client:{CLIENT_KEY}")
    read = await graph(client, chat, "member", f"client:{CLIENT_KEY}")
    assert [e["source"] for e in read["edges"]] == [ref] and read["root"]["degree"] == 1
    assert chat.issue_ref(private) not in str(read)


async def test_a_path_steps_through_a_client_only_when_its_kind_is_named(
    client: AsyncClient, db_session: AsyncSession, chat: Chat
) -> None:
    await with_client(db_session, chat, dedicated=True)
    one, two = [await add_issue(db_session, chat.world, name) for name in ("One", "Two")]
    reader = chat.world.user("participant")
    start, end = [await resolve_root(db_session, reader, chat.issue_ref(i)) for i in (one, two)]
    plain = await find_path(db_session, reader, start, end)
    named = await find_path(db_session, reader, start, end, types=["client_of"])
    assert not plain.edges
    assert [e.kind for e in named.edges] == ["client_of", "client_of"]


async def test_a_path_runs_through_a_chat_only_for_who_may_open_it(
    client: AsyncClient, db_session: AsyncSession, chat: Chat
) -> None:
    one, two = await discussed(client, db_session, chat), await discussed(client, db_session, chat, "Report", 2)
    for who, hops in (("participant", 2), ("member", 0)):
        reader = chat.world.user(who)
        start, end = [await resolve_root(db_session, reader, chat.issue_ref(i)) for i in (one, two)]
        path = await find_path(db_session, reader, start, end)
        assert len(path.edges or []) == hops, who


async def test_writers_show_only_with_the_setting_and_never_to_the_anonymous_reader(
    client: AsyncClient, db_session: AsyncSession, chat: Chat
) -> None:
    await discussed(client, db_session, chat)
    await sent(client, chat.world, chat.source, staff_says("s1", 10, text="On it"), staff_says("s2", 11, text="Done"))
    assert not edges(await graph(client, chat, "participant", chat.ref, kinds="wrote_in"), "wrote_in")
    await people_on(db_session, chat.world.project, "conversation_speaker")
    author = f"user:{chat.world.user('author').login}"
    [edge] = edges(await graph(client, chat, "participant", chat.ref, kinds="wrote_in"), "wrote_in")
    assert (edge["source"], edge["target"], edge["label"]) == (chat.ref, author, "3")
    read = await graph(client, chat, "participant", author, kinds="wrote_in")
    assert [e["source"] for e in edges(read, "wrote_in")] == [chat.ref]
    for who in OUTSIDE:
        assert_silent((await links(client, chat, who, author, kinds="wrote_in")).text, chat, who)
    assert (await links(client, chat, None, chat.ref)).status_code in (401, 404)


async def test_the_window_bounds_the_edges_by_when_they_were_made(
    client: AsyncClient, db_session: AsyncSession, chat: Chat
) -> None:
    ref = chat.issue_ref(await discussed(client, db_session, chat))
    tomorrow = (datetime.now(UTC) + timedelta(days=1)).date().isoformat()
    assert not edges(await graph(client, chat, "author", ref, since=tomorrow), "discussed_in")
    assert edges(await graph(client, chat, "author", ref, until=tomorrow), "discussed_in")


async def test_a_client_of_a_chat_in_a_project_it_left_is_not_shown(
    client: AsyncClient, db_session: AsyncSession, chat: Chat
) -> None:
    made = await with_client(db_session, chat)
    assert edges(await graph(client, chat, "author", chat.ref, kinds="with_client"), "with_client")
    await db_session.execute(delete(ClientProject).where(ClientProject.client_id == made.id))
    await db_session.commit()
    assert not edges(await graph(client, chat, "author", chat.ref, kinds="with_client"), "with_client")
