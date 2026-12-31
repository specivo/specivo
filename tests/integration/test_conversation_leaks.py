"""A restricted chat leaks nowhere: every reader against every surface, page, feed and write.

The world (``chat_leak_world``) has two ``members`` chats whose title, messages, history, topic, attachment, speaker,
participant, client and request each carry a unique string, linked to an issue and a page everybody in the project
reads. The surfaces are data (``chat_leak_surfaces``), run by the runner of the meetings suite (``leak_harness``):

- a reader outside gets no marker, no ref and no page address, and what a chat that does not exist gives;
- in the same test the same call shows a member the markers, and a count that is higher by just these chats;
- the words hidden by a redaction are in nobody's answer.

Every other read route of the app is walked (``chat_leak_walk``), and every write on a chat is refused outside.
``test_chat_leak_registry.py`` checks the lists against the router and the MCP registry. No AI at all is used.

Known limits: the broken rule is not tried on the tools, and the module switched off neither on the tools nor on the
feed; no reader has the view permission through a group or a public project, or is an agent of an administrator; the
sequential numbers of chats and requests show that there are others; webhooks are checked by the name of their events;
of the mails only the reminders are read; and search by meaning has its outsider in
test_conversation_search_vectors.py. The project refuses ``other_project`` before the rule of the chats is asked. An
external person who is visible answers 404 on an edit when a hidden chat names them too. An excerpt's id sent through
a meeting's route is not tried, and the fingerprint of the writes leaves out quote copies, details of the history and
the tables of the wiki.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, false, func, select, true, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from specivo.conversations import access
from specivo.conversations.models.conversation import Conversation
from specivo.core.config import get_settings
from specivo.models.notification import Notification, NotificationPreference
from specivo.models.project import EnabledModule
from specivo.models.security_audit import SecurityAuditLog
from specivo.realtime.publisher import RecordingPublisher, encode
from specivo.services import notification_email
from specivo.testing.no_ai import AiGuard
from tests.integration.browser_session import browser_headers
from tests.integration.chat_leak_surfaces import NO_CONTROL, SURFACES
from tests.integration.chat_leak_walk import walk, walkable
from tests.integration.chat_leak_world import (
    CLIENT_MARKERS,
    MARKERS,
    READERS,
    REDACTED,
    SECOND_KEYS,
    ChatLeakWorld,
    build_chat_leak_world,
)
from tests.integration.chat_leak_writes import STALE_WRITES, WRITES, ChatWrite, fingerprint, send_kwargs
from tests.integration.conversation_search_world import NOW
from tests.integration.ingest_world import send
from tests.integration.leak_harness import (
    MISSING_NUMBER,
    Surface,
    alike,
    as_read,
    changed,
    check,
    expand,
    report,
    request,
)
from tests.integration.leak_mcp_harness import refresh_rows
from tests.integration.meeting_world import call

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

#: Surfaces and routes for each test: see CHUNK in ``test_meetings_leak_sweep`` for why there is a limit.
# A request opens savepoints that are closed at the end of the test, all inside one another: some 1,000 are too many.
CHUNK, WALK_CHUNK = 6, 45


@pytest.fixture
async def chats(
    client: AsyncClient,
    db_session: AsyncSession,
    no_ai_instance: AiGuard,
    monkeypatch: pytest.MonkeyPatch,
    steady_readings: None,
) -> ChatLeakWorld:
    monkeypatch.setattr(get_settings(), "search_rate_limit_per_minute", 100_000)
    return await build_chat_leak_world(client, db_session)


def _chunks(kind: str) -> list[tuple[Surface, ...]]:
    surfaces = tuple(s for s in SURFACES if s.kind == kind)
    return [surfaces[i : i + CHUNK] for i in range(0, len(surfaces), CHUNK)]


def _ids(chunk: tuple[Surface, ...]) -> str:
    return f"{chunk[0].id}..{chunk[-1].id}"


async def test_the_account_is_told_to_who_manages_the_chat(client: AsyncClient, chats: ChatLeakWorld) -> None:
    """The one marker no plain member reads, so that its absence elsewhere says something."""
    url = f"/api/v1/projects/{chats.key}/conversations/chat/{chats.number}/people/"
    told = {who: (await call(client, chats.world, who, "GET", url)).text for who in ("author", "member")}
    assert {who: MARKERS["account"] in text for who, text in told.items()} == {"author": True, "member": False}


@pytest.mark.parametrize("chunk", [*_chunks("api"), *_chunks("web"), *_chunks("ics")], ids=_ids)
async def test_no_surface_tells_of_a_restricted_chat(
    client: AsyncClient, chats: ChatLeakWorld, chunk: tuple[Surface, ...]
) -> None:
    problems = [p for surface in chunk for p in await check(client, chats, surface, READERS, never=(REDACTED,))]
    assert not problems, report(problems)


@pytest.mark.parametrize("start", range(0, len(walkable()), WALK_CHUNK))
async def test_no_other_read_route_tells_of_a_restricted_chat(
    client: AsyncClient, chats: ChatLeakWorld, start: int
) -> None:
    problems = await walk(client, chats, walkable()[start : start + WALK_CHUNK])
    assert not problems, report(problems)


async def test_who_sees_no_clients_learns_none_from_a_chat(
    client: AsyncClient, db_session: AsyncSession, chats: ChatLeakWorld
) -> None:
    """The client of a restricted chat, to people who do not read the project's issues: neither name, key nor notes."""
    outside = [r for r in READERS if r.name in ("chats_only", "other_project", "former", "anonymous")]
    [member] = [r for r in READERS if r.name == "member"]
    shown, problems = set(), []
    for surface in (s for s in SURFACES if s.kind != "ics"):
        for reader in (*outside, member):
            resp = await request(client, chats, reader, surface)
            told = [m for m in CLIENT_MARKERS.values() if resp is not None and m in as_read(resp.text)]
            if told and reader is member:
                shown.add(surface.id)
            elif told:
                problems.append(f"[{surface.id}] {reader.name}: {told}")
    assert not problems, report(problems)
    assert {"chats.list", "clients.project", "web.chats.list", "requests.project"} <= shown


# ---------------------------------------------------------------------------
# Writes
# ---------------------------------------------------------------------------

#: Who is outside for a write: each has every right in the project but one, the one that keeps them out.
WRITERS = (
    "manager",
    "member",
    "issues_only",
    "outsider",
    "agent",
    "agent_for_manager",
    "scoped",
    "agent_for_author",
    "other_member",
    "participant_scoped",
)
WITH_A_BROWSER = ("manager", "issues_only")


async def _send(
    client: AsyncClient,
    cw: ChatLeakWorld,
    write: ChatWrite,
    who: str,
    session: dict[str, str] | None,
    *,
    missing: bool = False,
) -> Any:
    fields = cw.fields()
    if missing:
        fields |= dict.fromkeys(("n", "request", "dismissed"), MISSING_NUMBER)
    kwargs = send_kwargs(write, cw)
    headers = {**kwargs.pop("headers", {}), **(session or {"Authorization": f"Bearer {cw.world.keys[who]}"})}
    return await client.request(write.method, expand(write.route, fields), headers=headers, **kwargs)


@pytest.mark.parametrize("who", WRITERS)
async def test_no_write_reaches_a_restricted_chat_from_outside(
    client: AsyncClient, db_session: AsyncSession, chats: ChatLeakWorld, who: str
) -> None:
    before = await fingerprint(db_session)
    sessions = [None]
    if who in WITH_A_BROWSER:
        sessions.append(await browser_headers(client, chats.users[who].login))
    problems = []
    for write in WRITES:
        for session in sessions:
            where = f"[{write.id}] {who}{' in a browser' if session else ''}"
            refused = await _send(client, chats, write, who, session)
            missing = await _send(client, chats, write, who, session, missing=True)
            if refused.status_code != 404 or refused.json() != missing.json():
                problems.append(f"{where}: {refused.status_code} {refused.text[:200]} vs {missing.text[:200]}")
            problems += [f"{where}: {m!r} in the refusal" for m in (*chats.forbidden, REDACTED) if m in refused.text]
    after = await fingerprint(db_session)
    problems += [f"{table} changed" for table in before if before[table] != after[table]]
    assert not problems, report(problems)


async def test_the_same_writes_succeed_inside(
    client: AsyncClient, db_session: AsyncSession, chats: ChatLeakWorld
) -> None:
    sessions = {who: await browser_headers(client, chats.users[who].login) for who in ("author", "admin")}
    connection = db_session.bind
    assert isinstance(connection, AsyncConnection)
    problems = []
    for write in WRITES:
        # A request commits: only a savepoint of the connection, under the session, undoes what it did.
        await db_session.commit()
        savepoint = await connection.begin_nested()
        resp = await _send(client, chats, write, write.by, sessions[write.by] if write.browser else None)
        if resp.status_code not in write.ok:
            problems.append(f"[{write.id}] {write.by}: {resp.status_code} {resp.text[:300]}")
        await db_session.rollback()
        await savepoint.rollback()
        db_session.expire_all()
        await refresh_rows(db_session, chats.world)
    assert not problems, report(problems)


#: After the message of the open chat, at minute 240.
LATER = timedelta(hours=5)
#: What messages 1 to 5 of the chat say, beside their markers.
SAID = ("export fails", "Never mind", "Noted, thank you", "Can you look at it", "gate code")


@pytest.mark.parametrize("write", STALE_WRITES, ids=lambda write: write.id)
async def test_a_conflict_holds_no_words_of_the_chat(
    client: AsyncClient, db_session: AsyncSession, chats: ChatLeakWorld, write: ChatWrite
) -> None:
    """Who may open the chat is told to read it again; the answer itself quotes nothing."""
    before = await fingerprint(db_session)
    resp = await _send(client, chats, write, write.by, None)
    assert resp.status_code == 409 and "changed" in resp.text, resp.text
    assert not [m for m in (*chats.forbidden, *CLIENT_MARKERS.values(), *SAID, REDACTED) if m in as_read(resp.text)]
    assert before == await fingerprint(db_session)


async def test_the_list_of_answered_requests_without_an_issue_tells_of_no_restricted_chat(
    client: AsyncClient, db_session: AsyncSession, chats: ChatLeakWorld
) -> None:
    """The tab a project has that wants an issue for every request; the world's does not."""
    project = chats.world.project
    project.settings = {**(project.settings or {}), "request_requires_issue": True}
    await db_session.commit()
    path, params = "/projects/{key}/conversation-requests/", {"tab": "unlinked"}
    count = r're:data-sp-inbox-count="unlinked">(\d+)<'
    tab = Surface("unlinked", "web", path, params=params, shows=("title",), count=count, like_without=True)
    problems = await check(client, chats, tab, READERS, never=(REDACTED,))
    assert not problems, report(problems)


async def test_a_client_with_an_open_and_a_restricted_chat_has_the_figures_of_the_open_one(
    client: AsyncClient, db_session: AsyncSession, chats: ChatLeakWorld
) -> None:
    """The whole answer is compared by the surface; here, that the figures of the row are those of the open chat."""
    surface = next(s for s in SURFACES if s.id == "reports.client_activity")
    # The restricted chat spoke last, so that its time in the row would show.
    later = update(Conversation).where(Conversation.id == chats.chat_ids[0]).values(last_message_at=NOW + LATER)
    await db_session.execute(later)
    await db_session.commit()

    async def row(name: str) -> dict[str, Any]:
        [reader] = [r for r in READERS if r.name == name]
        resp = await request(client, chats, reader, surface)
        assert resp is not None and resp.status_code == 200, name
        [found] = [item for item in resp.json()["items"] if item["client"]["name"] == "ACME Retail"]
        return found

    inside = await row("author")
    outside = {name: await row(name) for name in ("manager", "project_member")}
    async with changed(chats, chats.removal()):
        assert {name: await row(name) for name in outside} == outside
    for seen in outside.values():
        assert inside["client_messages"] > seen["client_messages"] == 1
        assert datetime.fromisoformat(inside["last_message_at"]) > datetime.fromisoformat(seen["last_message_at"])


async def test_a_dialog_that_came_too_late_tells_nothing(client: AsyncClient, chats: ChatLeakWorld) -> None:
    """The dialog of a request that waits no longer: 409 inside without a word, 404 outside like one of no request."""
    late = Surface("late", "web", f"/projects/{{key}}/conversation-requests/{chats.ids['dismissed']}/dialog/link/")
    none = Surface("none", "web", f"/projects/{{key}}/conversation-requests/{MISSING_NUMBER}/dialog/link/")
    for reader in (r for r in READERS if r.name in ("author", "manager", "project_member", "no_view", "former")):
        resp = await request(client, chats, reader, late)
        gone = await request(client, chats, reader, none)
        assert resp is not None and gone is not None
        assert resp.status_code == (409 if reader.may_open else 404), reader.name
        assert not [m for m in (*chats.forbidden, *SAID, REDACTED) if m in as_read(resp.text)], reader.name
        assert reader.may_open or alike(resp.text, gone.text), reader.name


async def test_a_refused_write_of_an_agent_is_on_record_once(
    client: AsyncClient, db_session: AsyncSession, chats: ChatLeakWorld
) -> None:
    """The account is in the chat and its person is not: 404, and one row however often it tries."""
    [write] = [w for w in WRITES if w.id == "chat.update"]
    for _ in range(3):
        assert (await _send(client, chats, write, "agent_for_manager", None)).status_code == 404
    kept = select(func.count()).where(
        SecurityAuditLog.event_type == "on_behalf_of_refused",
        SecurityAuditLog.user_id == chats.users["agent_for_manager"].id,
    )
    assert await db_session.scalar(kept) == 1


# ---------------------------------------------------------------------------
# What leaves without being asked for
# ---------------------------------------------------------------------------


async def test_no_mail_tells_of_a_restricted_chat(db_session: AsyncSession, chats: ChatLeakWorld) -> None:
    """The same reminder waits in everybody's inbox; only who may still open the chat gets a mail of it."""
    names = tuple(chats.notifications)
    for name in names:
        db_session.add(NotificationPreference(user_id=chats.users[name].id, category="direct", in_app=True, email=True))
    await db_session.execute(
        update(Notification)
        .where(Notification.conversation_id == chats.chat_ids[0])
        .values(email_due_at=datetime.now(UTC) - timedelta(minutes=1))
    )
    await db_session.commit()
    names_of = {chats.users[name].email: name for name in names}
    claim = await notification_email.claim_due(db_session)
    sent = {
        names_of[mail.to_email]: f"{mail.payload.title}\n{mail.payload.body_text}\n{mail.payload.body_html}"
        for mail in claim.outgoing
        if mail.to_email in names_of
    }
    # The key of "scoped" is limited to another project; the account itself is in the chat.
    inside = {r.who for r in READERS if r.may_open and r.controls} | {"scoped"}
    assert "participant" in sent and MARKERS["title"] in sent["participant"]
    told = {name for name, body in sent.items() if any(m in body for m in (*chats.forbidden, REDACTED))}
    assert told <= inside, told - inside
    assert not any(REDACTED in body for body in sent.values())


async def test_an_account_opens_no_live_connection(client: AsyncClient, chats: ChatLeakWorld) -> None:
    """Accounts are among the topics of an event, but the ticket of a socket is for a browser session of a person."""
    for who in ("agent_for_manager", "autonomous_outside"):
        resp = await call(client, chats.world, who, "POST", "/api/v1/realtime/ticket/")
        assert resp.status_code == 403, resp.text


async def test_live_events_carry_ids_to_readers_only(
    client: AsyncClient, chats: ChatLeakWorld, realtime_recorder: RecordingPublisher
) -> None:
    realtime_recorder.clear()
    who = {"external_user_id": MARKERS["account"], "display_name": MARKERS["speaker"], "username": MARKERS["username"]}
    text = f"{MARKERS['message']} again"
    event = {
        "type": "message",
        "external_id": "live",
        "occurred_at": chats.fields()["now"],
        "sender": who,
        "text": text,
    }
    resp = await send(client, chats.world, chats.source, event)
    assert resp.status_code == 200 and resp.json()["results"][0]["result"] == "stored", resp.text
    session = await browser_headers(client, chats.users["author"].login)
    by_id = {w.id: w for w in WRITES}
    # Who is in the chat changes last: from then on only the author is told.
    for name in ("message.mark", "message.link", "request.assign", "message.delete", "chat.members"):
        done = await _send(client, chats, by_id[name], "author", session if by_id[name].browser else None)
        assert done.status_code in by_id[name].ok, f"{name}: {done.text}"
    events = [e for e in (*realtime_recorder.flush(), *realtime_recorder.published)]
    assert events, "no event was sent: the check below proves nothing"
    body = "\n".join(encode(e) for e in events)
    assert not [m for m in (*chats.forbidden, REDACTED) if m in body]
    names = {f"user:{user.id}": name for name, user in chats.users.items()}
    told = {names[topic] for e in events for topic in e.topics}
    assert "author" in told
    # Accounts are told too, but have no socket: a live connection is for a browser session of a person.
    people = {name for name in told if not chats.users[name].is_service_account}
    inside = {r.who for r in READERS if r.may_open}
    # These keys are limited to another project; the people may open the chat.
    assert people - {*SECOND_KEYS, "scoped"} <= inside, "a person who may not open the chat learns that it changed"


# ---------------------------------------------------------------------------
# The sweep catches a broken rule
# ---------------------------------------------------------------------------

_CLIENTS = "clients are data of the project, not of its chats (specivo.services.client_access)"
#: Surfaces that show the same whatever the rule says, and why.
UNGUARDED: dict[str, str] = {
    "clients.list": _CLIENTS,
    "clients.detail": _CLIENTS,
    "clients.project": _CLIENTS,
    "web.clients.list": _CLIENTS,
    "web.clients.edit": _CLIENTS,
    "web.clients.projects": _CLIENTS,
    "web.chats.clients": _CLIENTS,
    "web.chats.clients.q": _CLIENTS,
    "search.control": "the search that finds no chat",
    "wiki.graph": "pages and the links between them only",
}
#: Surfaces whose visible part is no chat, so that nobody misses anything there once the rule lets nobody in.
SHOW_THE_REST = {"web.issue_page", "web.wiki_page"}
#: Enough here: two inside, of whom one manages the chat, and two outside, of whom one manages the project.
FEW = tuple(r for r in READERS if r.name in ("author", "member", "project_member", "manager"))
#: What a problem says when the rule lets somebody in: a marker, a count, or an answer that depends on the chat.
TOLD = re.compile(r"in the body|: count \d+, expected|differs from")


@pytest.mark.parametrize("everybody", [True, False], ids=["lets-everybody-in", "lets-nobody-in"])
@pytest.mark.parametrize("chunk", _chunks("api") + _chunks("web"), ids=_ids)
async def test_a_broken_rule_is_reported_on_every_surface(
    client: AsyncClient,
    chats: ChatLeakWorld,
    monkeypatch: pytest.MonkeyPatch,
    chunk: tuple[Surface, ...],
    everybody: bool,
) -> None:
    before = [p for s in chunk for p in await check(client, chats, s, FEW)]
    assert not before, report(before)
    monkeypatch.setattr(access, "_grant_clause", lambda *_args: true() if everybody else false())
    silent = set()
    for surface in (s for s in chunk if not s.absent_for_all and s.id not in NO_CONTROL):
        problems = await check(client, chats, surface, FEW)
        if not any(TOLD.search(p) or not everybody for p in problems):
            silent.add(surface.id)
    known = UNGUARDED.keys() | (set() if everybody else SHOW_THE_REST)
    assert silent == known & {s.id for s in chunk}, "surfaces that did not notice the broken rule"


async def test_with_the_module_off_nobody_reads_a_chat(
    client: AsyncClient, db_session: AsyncSession, chats: ChatLeakWorld
) -> None:
    """The first step of the rule binds the author and administrators too."""
    project = chats.world.project.id
    off = delete(EnabledModule).where(EnabledModule.project_id == project, EnabledModule.name == access.MODULE)
    await db_session.execute(off)
    await db_session.commit()
    readers = [r for r in READERS if r.name in ("author", "admin", "project_member")]
    problems = []
    for surface in (s for s in SURFACES if s.kind != "ics" and s.id not in SHOWN_WITHOUT_THE_MODULE):
        for reader in readers:
            resp = await request(client, chats, reader, surface)
            told = [m for m in (*chats.forbidden, REDACTED) if resp is not None and m in as_read(resp.text)]
            if surface.echoes_ref:
                told = [m for m in told if m != chats.item_ref]
            if told:
                problems.append(f"[{surface.id}] {reader.name}: {told}")
    assert not problems, report(problems)


#: Surfaces that go on telling of a chat with the module off, and why.
SHOWN_WITHOUT_THE_MODULE: dict[str, str] = {}


async def test_every_reader_was_told_of_the_chat_once(db_session: AsyncSession, chats: ChatLeakWorld) -> None:
    """The inbox checks need a row to hide: each reader has one about the chat."""
    rows = await db_session.scalars(
        select(Notification.user_id).where(Notification.conversation_id == chats.chat_ids[0])
    )
    assert {chats.users[name].id for name in chats.notifications} <= set(rows)
    assert {r.who for r in READERS if r.who and not r.may_open} - SECOND_KEYS <= chats.notifications.keys()
