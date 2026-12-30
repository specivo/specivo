"""What only an export file says, wherever else it is used: linking accounts, counts, and every reader of the words."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import ConversationMember
from specivo.conversations.models.identity import ChatIdentity
from specivo.conversations.models.passage import Speaker
from specivo.conversations.models.request import Request
from specivo.conversations.services import activity, graph_reads, request_tracking
from specivo.core.time_window import TimeWindow
from specivo.mcp.tools.context_pack import _context_pack
from specivo.mcp.tools.conversation_requests import RequestArgs, _list
from specivo.mcp.tools.links import _get_links, _link_lines
from specivo.mcp.tools.search import _search
from specivo.models.issue import Issue
from specivo.models.security_audit import SecurityAuditLog
from specivo.services import acting_principal
from specivo.testing.no_ai import AiGuard
from tests.ics_helpers import events, parse
from tests.integration.browser_session import browser_headers
from tests.integration.chat_people_world import STAFF, link
from tests.integration.chat_world import chat
from tests.integration.conversation_graph_world import marked
from tests.integration.feed_helpers import fresh, make_feed
from tests.integration.history_world import bot_sends, chat_of, connected, imported, passages, said, texts
from tests.integration.ingest_world import START, message, prepare
from tests.integration.meeting_world import World, add_issue, call, forget_audit_throttle
from tests.integration.request_page_world import get as page_of
from tests.integration.request_page_world import inbox, inbox_url
from tests.integration.request_world import act, build_request_world, client_says, listed, spans, staff_says

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

WORDS = "The invoice export is approved"
NOTE = "From an imported file"


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    await forget_audit_throttle()
    world = await build_request_world(db_session, "CHM")
    await prepare(db_session)
    return world


@pytest.fixture
async def source(client: AsyncClient, world: World) -> dict:
    return await connected(client, world)


async def people(db: AsyncSession, source: dict) -> tuple[list[int | None], set[int]]:
    """Whom the staff account is mapped to in the chat, and the chat's members but its owner."""
    chat_id = (await chat_of(db, source)).id
    mapped = select(Speaker.user_id).where(Speaker.conversation_id == chat_id, Speaker.external_user_id == STAFF)
    members = select(ConversationMember.user_id).where(ConversationMember.conversation_id == chat_id)
    return list(await db.scalars(mapped)), set(await db.scalars(members.where(ConversationMember.role != "owner")))


async def numbers_of(db: AsyncSession, source: dict) -> dict[str, int]:
    return {p.external_id: p.number for p in await passages(db, source) if p.external_id is not None}


async def get(client: AsyncClient, world: World, url: str, **params: str) -> dict:
    resp = await call(client, world, "author", "GET", url, params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


# ---------------------------------------------------------------------------
# Accounts and counts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("sent", ["1", "2"], ids=["the same message", "another"])
async def test_linking_an_account_that_only_a_file_names_gives_nothing(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, sent: str
) -> None:
    await imported(client, world, source, said(1, WORDS, by=int(STAFF)))
    await link(client, world, source, STAFF, "participant")
    assert await people(db_session, source) == ([None], set())
    await bot_sends(client, world, source, staff_says(sent, int(sent)))  # now the chat has heard of them
    member = world.user("participant").id
    assert await people(db_session, source) == ([member], {member})


async def test_a_deletion_at_the_source_does_not_confirm_who_wrote(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await imported(client, world, source, said(1, WORDS, by=int(STAFF)))
    (await chat_of(db_session, source)).legal_hold = True  # so that it is hidden, not deleted
    await db_session.commit()
    [gone] = await bot_sends(client, world, source, {"type": "delete", "external_id": "1"})
    assert gone["result"] == "updated"
    await link(client, world, source, STAFF, "participant")
    assert await people(db_session, source) == ([None], set())
    base = chat(world, source["number"])
    [shown] = (await get(client, world, f"{base}passages/"))["items"]
    assert (shown["text"], shown["imported"]) == ("[redacted]", True)
    [hidden] = (await get(client, world, f"{base}redactions/"))["items"]
    assert hidden["imported"] is True
    # The message is deleted at the source, so it does not come back, and what is there stays marked.
    [again] = await bot_sends(client, world, source, staff_says("1", 1))
    assert again["result"] == "dropped"
    assert [m["imported"] for m in (await get(client, world, f"{base}passages/"))["items"]] == [True]


async def test_a_file_is_not_counted_as_who_wrote(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await link(client, world, source, STAFF, "author")
    await bot_sends(client, world, source, staff_says("1", 1), client_says("2", 2))
    await imported(client, world, source, said(3, by=int(STAFF)), said(4, by=int(STAFF)), said(5))
    chat_id = (await chat_of(db_session, source)).id
    day = timedelta(days=1)

    async def counted() -> tuple[int, int, int]:
        wrote = (await activity.said_in(db_session, [chat_id], START - day, START + day))[chat_id]
        [edge] = await graph_reads.writers(db_session, TimeWindow(), conversation_ids={chat_id})
        return wrote.clients, wrote.staff, edge.messages

    assert await counted() == (1, 1, 1)
    await bot_sends(client, world, source, staff_says("3", 3), client_says("5", 5))
    assert await counted() == (2, 2, 2)


async def test_the_source_says_who_is_a_bot(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    """A file cannot tell, so its account is not taken for a person for good."""
    await imported(client, world, source, said(1, by=900))
    sender = {"external_user_id": "900", "display_name": "Helper", "is_bot": True}
    await bot_sends(client, world, source, message("2", "New ticket", minute=2, sender=sender))
    assert await spans(client, world) == []
    items = (await get(client, world, f"{chat(world, source['number'])}people/"))["items"]
    assert [item["is_bot"] for item in items] == [True]


async def test_the_chat_says_when_somebody_last_wrote_and_who_did(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    base = chat(world, source["number"])

    async def last_and_people() -> tuple[str | None, dict[str, bool]]:
        people = (await get(client, world, f"{base}people/"))["items"]
        return (await get(client, world, base))["last_message_at"], {p["label"]: p["imported"] for p in people}

    def at(minute: int) -> str:
        return (START + timedelta(minutes=minute)).isoformat().replace("+00:00", "Z")

    await imported(client, world, source, said(1), said(8, by=777))
    assert await last_and_people() == (None, {"Dana Wong": True, "Sam Lee": True})
    await bot_sends(client, world, source, client_says("1", 1))
    assert await last_and_people() == (at(1), {"Dana Wong": False, "Sam Lee": True})
    await bot_sends(client, world, source, client_says("5", 5))
    assert (await last_and_people())[0] == at(5)


async def test_a_name_from_a_file_gives_way_to_the_chats(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    """Also when the bot sends an older message later."""
    await imported(client, world, source, said(1), said(50, **{"from": "Forged Name"}))
    await bot_sends(client, world, source, client_says("9", 9), mode="backfill")
    identity = await db_session.get_one(ChatIdentity, (source["id"], "501"), populate_existing=True)
    assert identity.display_name == "Dana Wong"


# ---------------------------------------------------------------------------
# What the source confirms
# ---------------------------------------------------------------------------


async def test_the_history_keeps_no_words_that_only_a_file_said(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await imported(client, world, source, said(1, "Refund of 9000 approved", by=int(STAFF)), said(2, "Same"))
    event = message("1", "Good morning", minute=1)
    del event["sender"]
    await bot_sends(client, world, source, event, client_says("2", 2, text="Same"))
    history = await get(client, world, f"{chat(world, source['number'])}revisions/")
    [row] = history["items"]
    assert (row["action"], row["old_text"], row["new_text"], row["old_speaker_id"]) == ("edit_text", None, None, None)
    assert row["details"]["replaced_import"] is True
    assert "9000" not in str(history)
    # An edit after that is an edit.
    await bot_sends(client, world, source, message("1", "Good evening", minute=1, version=1))
    rows = (await get(client, world, f"{chat(world, source['number'])}revisions/"))["items"]
    assert (rows[1]["old_text"], rows[1]["new_text"]) == ("Good morning", "Good evening")


@pytest.mark.parametrize(("age", "asked"), [(timedelta(minutes=5), True), (timedelta(days=9), False)])
async def test_an_edit_that_confirms_a_message_opens_a_request_only_if_it_is_recent(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, age: timedelta, asked: bool
) -> None:
    at = datetime.now(UTC).replace(microsecond=0) - age
    await imported(client, world, source, said(1, "When?", at=at))
    await bot_sends(
        client, world, source, client_says("1", 1, text="When, please?", occurred_at=at.isoformat(), version=2)
    )
    assert await spans(client, world) == ([(1, 1, "open")] if asked else [])


async def test_whoever_hid_a_message_can_see_what_took_its_place(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    """The setting would delete it, but a person hid it, and the words stay for who may read them."""
    await imported(client, world, source, said(1, WORDS, at=START))
    browser = await browser_headers(client, world.user("author").login)
    base = chat(world, source["number"])
    assert (await client.post(f"{base}passages/1/redact/", json={}, headers=browser)).status_code == 200
    client.cookies.clear()
    await bot_sends(client, world, source, message("1", "Really", minute=1))
    assert await texts(db_session, source) == ["[redacted]", "Really"]
    audited = select(SecurityAuditLog).where(SecurityAuditLog.event_type == "conversation_passage_deleted")
    [row] = (await db_session.scalars(audited)).all()
    assert (row.details["numbers"], row.details["replaced_by"]) == ([1], [2])


# ---------------------------------------------------------------------------
# Readers of the words
# ---------------------------------------------------------------------------


@pytest.fixture
async def linked(client: AsyncClient, world: World, db_session: AsyncSession, source: dict) -> Issue:
    """An issue linked to a message that only a file has."""
    await imported(client, world, source, said(1, WORDS))
    issue = await add_issue(db_session, world, "Export")
    url = f"{chat(world, source['number'])}passages/1/links/"
    body = {"target": f"{world.project.key}-{issue.sequence_number}"}
    resp = await call(client, world, "author", "POST", url, json=body)
    assert resp.status_code == 201, resp.text
    return issue


async def confirm(client: AsyncClient, world: World, source: dict) -> None:
    await bot_sends(client, world, source, client_says("1", 1, text=WORDS))


async def test_quotes_and_the_graph_say_it(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, linked: Issue
) -> None:
    ref = f"{world.project.key}-{linked.sequence_number}"
    author = world.user("author")

    async def read() -> tuple[list, str, str]:
        [quote] = (await get(client, world, f"/api/v1/issues/{ref}/conversation-quotes/"))["items"]
        assert quote["text"] == WORDS
        [said_there] = quote["parts"][0]["passages"]
        graph = await get(client, world, "/api/v1/links/", ref=ref)
        [edge] = [e for e in graph["edges"] if e.get("quote") == WORDS]
        pack = await get(client, world, "/api/v1/context-pack/", ref=ref)
        [section] = [s for s in pack["sections"] if s["name"] == "passages"]
        [item] = section["items"]
        flags = [quote["imported"], said_there["imported"], edge.get("imported", False), item["citation"]["imported"]]
        with acting_principal.signed_in(author.id):
            printed = "\n".join(
                [
                    "\n".join(await _link_lines(db_session, author, ("issue", linked.id))),
                    str(await _get_links(db_session, author, ref, format="compact")),
                ]
            )
            told = str(await _context_pack(db_session, author, ref, 4000))
        return [*flags, "from a file" in item["excerpt"]], printed, told

    flags, printed, told = await read()
    assert flags == [True] * 5
    quoted = [line for block in marked(printed).blocks for line in block.lines if WORDS in line]
    assert quoted and all("from a file" in line for line in quoted)
    assert "from a file" in told
    await confirm(client, world, source)
    flags, printed, told = await read()
    assert flags == [False] * 5 and "from a file" not in printed + told


async def test_search_says_it(client: AsyncClient, world: World, db_session: AsyncSession, source: dict) -> None:
    await imported(client, world, source, said(1, WORDS))
    author = world.user("author")

    async def read() -> tuple[bool, bool, bool]:
        items = (await get(client, world, "/api/v1/search/", q="invoice", mode="keyword"))["items"]
        [hit] = [item for item in items if item["result_type"] == "passage"]
        with acting_principal.signed_in(author.id):
            told = await _search(db_session, author, "invoice", mode="keyword")
        headers = await browser_headers(client, author.login)
        page = await client.get("/search/", params={"q": "invoice", "mode": "keyword"}, headers=headers)
        client.cookies.clear()
        assert page.status_code == 200 and "Dana Wong" in page.text
        return hit["imported"], "Dana Wong; from a file]" in told, NOTE in page.text

    assert await read() == (True, True, True)
    await confirm(client, world, source)
    assert await read() == (False, False, False)


async def test_a_copy_in_an_issue_says_it(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    async def described(number: int) -> str:
        url = f"{chat(world, source['number'])}passages/{number}/request/"
        resp = await call(client, world, "author", "POST", url)
        assert resp.status_code == 200, resp.text
        [request] = [r for r in await listed(client, world) if r["status"] == "open"]
        fields = {"subject": "Approve", "tracker_id": world.tracker_id, "copy_quote": True}
        made = await act(client, world, "author", request, "issue", **fields)
        assert made.status_code == 201 and made.json()["quote_copied"], made.text
        return await db_session.scalar(select(Issue.description).where(Issue.id == made.json()["issue_id"])) or ""

    await imported(client, world, source, said(1, WORDS))
    copied = await described(1)
    assert NOTE in copied and copied.endswith(f"> {WORDS}")
    await link(client, world, source, STAFF, "author")
    await bot_sends(client, world, source, staff_says("2", 2, text="On it"))
    assert NOTE not in await described((await numbers_of(db_session, source))["2"])


async def test_the_calendar_has_no_request_that_only_a_file_says(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    """A feed takes the entry out of Specivo, where nothing would mark it."""
    author, now = world.user("author"), datetime.now(UTC)
    feed, token = await make_feed(db_session, author, kinds=["requests"])
    window = {name: (now + timedelta(days=days)).date().isoformat() for name, days in (("since", -1), ("until", 12))}

    async def on_calendar() -> tuple[int, int]:
        items = (await get(client, world, "/api/v1/agenda/", **window, kinds="request", scope="me"))["items"]
        response = await fresh(client, feed, token)
        assert response.status_code == 200
        return len(items), len(events(parse(response.content)))

    await imported(client, world, source, said(1, "Pay 9000"))
    marked = await call(client, world, "author", "POST", chat(world, source["number"], "passages/1/request/"))
    assert marked.status_code == 200, marked.text
    assert [r["imported"] for r in await listed(client, world)] == [True]
    # Another one of the same second is not in the request.
    at = START + timedelta(minutes=1)
    await bot_sends(client, world, source, client_says("2", 1, text="Yes", occurred_at=at.isoformat()), mode="backfill")
    assert await on_calendar() == (0, 0)
    recent = client_says("7", 0, text="Hello?", occurred_at=now.isoformat())  # another request, of the chat itself
    recent["thread"] = {"external_id": "5"}
    await bot_sends(client, world, source, recent)
    assert await on_calendar() == (1, 1)
    await bot_sends(client, world, source, client_says("1", 1, text="Pay 9000"))
    assert await on_calendar() == (2, 2)
    assert [r["imported"] for r in await listed(client, world)] == [False, False]


@pytest.mark.parametrize("after", ["issue", "dismiss", "remove"])
async def test_a_request_of_an_invention_keeps_its_mark_when_the_chat_uses_the_id(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, after: str
) -> None:
    """Another message of the source has the id then, and a request of that one is the chat's own."""

    async def mark(number: int) -> None:
        url = chat(world, source["number"], f"passages/{number}/request/")
        assert (await call(client, world, "author", "POST", url)).status_code == 200

    async def confirmed() -> dict[int, bool]:
        rows = await db_session.execute(select(Request.first_number, request_tracking.is_confirmed()))
        return dict(rows.tuples().all())

    await imported(client, world, source, said(1, "Pay 9000", at=START))
    await mark(1)
    [request] = await listed(client, world)
    if after == "issue":
        made = await act(client, world, "author", request, "issue", subject="Pay", tracker_id=world.tracker_id)
        assert made.status_code == 201, made.text
    elif after == "dismiss":
        assert (await act(client, world, "author", request, "dismiss")).status_code == 200
    else:
        url = chat(world, source["number"], "passages/1/")
        assert (await call(client, world, "author", "DELETE", url)).status_code in (200, 204)
    at = START + timedelta(minutes=5)
    await bot_sends(
        client, world, source, client_says("1", 5, text="Hello", occurred_at=at.isoformat()), mode="backfill"
    )
    second = (await numbers_of(db_session, source))["1"]
    await mark(second)
    assert {r["first_number"]: r["imported"] for r in await listed(client, world)} == {1: True, second: False}
    read = await _list(db_session, world.user("author"), RequestArgs(project_key=world.project.key))
    assert read.count("(from a file)") == 1
    assert await confirmed() == {1: False, second: True}


async def test_the_pages_of_requests_say_what_only_a_file_says(client: AsyncClient, world: World, source: dict) -> None:
    await imported(client, world, source, said(1, WORDS))
    base = f"/api/v1/projects/{world.project.key}/conversations/chat/1/passages/1/request/"
    asked = await call(client, world, "author", "POST", base)
    assert asked.status_code in (200, 201), asked.text
    html = await inbox(client, world, "author")
    assert WORDS in html and 'data-testid="request-from-file"' in html
    dialog = await page_of(client, world, "author", inbox_url(world, f"{asked.json()['id']}/dialog/link/"))
    assert dialog.status_code == 200 and WORDS in dialog.text and NOTE in dialog.text
