"""Expired messages, seen by the people who could read them: gone from every read, and they do not come back.

The messages are sent in December 2026 and the run is in February 2029, with
24 months for chats and, where a test says so, for meetings.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations import api as conversations
from specivo.conversations.models.conversation import MessageKey
from specivo.conversations.models.excerpt import Excerpt
from specivo.conversations.models.passage import Passage, PassageRedaction
from specivo.conversations.services import retention_run
from specivo.core.config import get_settings
from specivo.models.meeting import Meeting
from specivo.models.passage_link import PassageLink
from specivo.models.security_audit import SecurityAuditLog
from specivo.services import conversation_retention
from specivo.testing.no_ai import AiGuard
from tests.integration.conversation_search_world import meeting_row, meeting_with, refs, said, write
from tests.integration.ingest_world import START, conversation_of, message, prepare, sent, stored
from tests.integration.meeting_world import World, call, forget_audit_throttle
from tests.integration.request_world import (
    act,
    build_request_world,
    client_says,
    in_chat,
    listed,
    listing,
    request_row,
    with_staff,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

LATER = datetime(2029, 2, 10, 3, 20, tzinfo=UTC)


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard, monkeypatch: pytest.MonkeyPatch) -> World:
    await forget_audit_throttle()
    monkeypatch.setattr(get_settings(), "conversation_retention_chat_months", 24)
    monkeypatch.setattr(retention_run, "RETRY_AFTER", ())
    return await build_request_world(db_session, "CRJ")


@pytest.fixture
async def source(client: AsyncClient, world: World, db_session: AsyncSession) -> dict:
    made = await with_staff(client, db_session, world)
    await prepare(db_session)
    return made


async def _count(db: AsyncSession, model: type) -> int:
    return int(await db.scalar(select(func.count()).select_from(model)) or 0)


async def test_an_expired_message_is_in_no_read_and_cannot_come_back(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    first = client_says("q1", 1, text="The lighthouse code is due")
    await write(client, world, source, first)
    [request] = await listed(client, world)
    made = await act(
        client, world, "author", request, "issue", subject="Open the gate", tracker_id=world.tracker_id, copy_quote=True
    )
    assert made.status_code == 201, made.text
    issue_ref = made.json()["issue_ref"]
    links = await in_chat(db_session, world, source, "links/")
    assert len((await call(client, world, "author", "GET", links)).json()) == 1
    assert await refs(client, world, "author", "lighthouse", date_from="2026-12-01") != set()

    result = await conversation_retention.run_and_audit(db_session, LATER)
    assert not result.failures
    assert [m.messages for m in result.dropped if m.messages] == [1]

    assert await refs(client, world, "author", "lighthouse", date_from="2026-12-01") == set()
    for tail in ("", "passages/", "links/", "redactions/", "quote-copies/"):
        resp = await call(client, world, "author", "GET", await in_chat(db_session, world, source, tail))
        assert resp.status_code == 200, (tail, resp.text)
        assert "lighthouse" not in resp.text.replace(issue_ref, ""), tail
    assert (await call(client, world, "author", "GET", links)).json() == []
    assert await listed(client, world) == []
    # The issue stays, with the quote somebody copied into it and no link to what is gone.
    issue = await call(client, world, "author", "GET", f"/api/v1/issues/{issue_ref}/")
    assert issue.status_code == 200, issue.text
    assert (await _count(db_session, PassageLink), await _count(db_session, Excerpt)) == (0, 0)
    quotes = await call(client, world, "author", "GET", f"/api/v1/issues/{issue_ref}/meeting-quotes/")
    assert (quotes.status_code, quotes.json()["items"]) == (200, [])

    # Sent again, live or as history: dropped, and nothing of it is stored.
    for mode in ("live", "backfill"):
        [row] = await sent(client, world, source, first, mode=mode)
        assert (row["result"], row["reason"]) == ("dropped", "too_old_for_retention"), mode
    assert await stored(db_session, source) == []
    assert await _count(db_session, MessageKey) == 0


async def test_a_request_and_an_issue_keep_the_messages_that_did_not_expire(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    # 03:00 one day and 02:00 the next: the run's midnight falls between them.
    await write(
        client,
        world,
        source,
        client_says("q1", 0, text="The lighthouse"),
        client_says("q2", 23 * 60, text="The second"),
    )
    rows = await listed(client, world)
    request = await request_row(db_session, rows[0]["id"])
    request.first_number, request.last_number, request.last_at = 1, 2, START + timedelta(hours=23)
    chat = await conversation_of(db_session, source)
    assert chat is not None
    chat.conversation_retention_days = 30
    await db_session.commit()
    before = next(r for r in await listed(client, world) if r["id"] == request.id)
    made = await act(client, world, "author", before, "issue", subject="Gate", tracker_id=world.tracker_id)
    assert made.status_code == 201, made.text
    links = await in_chat(db_session, world, source, "links/")
    assert (await call(client, world, "author", "GET", links)).json()[0]["numbers"] == [1, 2]

    result = await conversation_retention.run_and_audit(db_session, START + timedelta(days=31, hours=1))
    assert (result.failures, sum(result.messages.values())) == ([], 1)
    assert [p.text for p in await stored(db_session, source)] == ["The second"]
    [link] = (await call(client, world, "author", "GET", links)).json()
    assert link["numbers"] == [2]
    left = await call(client, world, "author", "GET", listing(world, "?status=linked"))
    assert left.status_code == 200, left.text
    assert "lighthouse" not in left.text


async def test_a_held_chat_takes_no_harm_and_still_receives(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await write(client, world, source, message("1", "The lighthouse"))
    chat = await conversation_of(db_session, source)
    assert chat is not None
    chat.legal_hold = True
    await db_session.commit()
    result = await conversation_retention.run_and_audit(db_session, LATER)
    assert [p.text for p in await stored(db_session, source)] == ["The lighthouse"]
    assert not result.messages
    [row] = await sent(client, world, source, message("2", minute=1), mode="backfill")
    assert row["result"] == "stored"


async def test_what_is_deleted_in_a_held_chat_is_only_hidden(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await write(client, world, source, message("1", "The lighthouse"), message("2", "The gate", minute=1))
    chat = await conversation_of(db_session, source)
    assert chat is not None
    chat.legal_hold = True
    await db_session.commit()
    [row] = await sent(client, world, source, {"type": "delete", "external_id": "1"})
    assert row["result"] == "updated"
    passages = await in_chat(db_session, world, source, "passages/")
    assert "lighthouse" not in (await call(client, world, "author", "GET", passages)).text
    [hidden] = await db_session.scalars(select(PassageRedaction).where(PassageRedaction.conversation_id == chat.id))
    assert hidden.text == "The lighthouse"
    audited = await db_session.scalar(
        select(SecurityAuditLog).where(SecurityAuditLog.event_type == "conversation_passage_deleted")
    )
    assert audited is not None and audited.details["mode"] == "hide"

    here = await call(client, world, "author", "DELETE", f"{passages}2/")
    assert (here.status_code, here.json()["errors"][0]["code"]) == (409, "conversation_on_hold"), here.text
    assert [p.text for p in await stored(db_session, source)][1] == "The gate"


async def test_a_held_transcript_is_not_replaced(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    number = await meeting_with(client, world, ("Alex", "The lighthouse budget"))
    row = await meeting_row(db_session, world, number)
    row.legal_hold = True
    await db_session.commit()
    files = {"file": ("call.vtt", b"WEBVTT\n\n00:00:00.000 --> 00:00:04.000\n<v Alex>Again</v>\n", "text/vtt")}
    url = f"{world.base}{number}/transcript/"
    again = await call(client, world, "author", "POST", url, files=files, data={"mode": "replace"})
    assert (again.status_code, again.json()["errors"][0]["code"]) == (409, "conversation_on_hold"), again.text
    assert await refs(client, world, "author", "lighthouse") != set()


async def test_an_expired_transcript_leaves_a_meeting_without_one(
    client: AsyncClient, world: World, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    number = await meeting_with(client, world, ("Alex", "The lighthouse budget"), ("Dana", "Agreed"))
    made = await call(
        client,
        world,
        "author",
        "POST",
        f"{world.base}{number}/excerpt-issue/",
        json={"parts": [{"from": 1}], "subject": "Budget", "tracker_id": world.tracker_id, "copy_quote": False},
    )
    assert made.status_code == 201, made.text
    quotes = f"/api/v1/issues/{made.json()['issue_ref']}/meeting-quotes/"
    assert (await call(client, world, "author", "GET", quotes)).json()["total_count"] == 1

    # Meetings are kept for good unless the instance says otherwise.
    await conversation_retention.run_and_audit(db_session, LATER)
    assert await refs(client, world, "author", "lighthouse", date_from="2026-01-01") != set()

    monkeypatch.setattr(get_settings(), "conversation_retention_meeting_months", 24)
    await conversation_retention.run_and_audit(db_session, LATER + timedelta(days=62))
    assert await refs(client, world, "author", "lighthouse", date_from="2026-01-01") == set()
    assert (await call(client, world, "author", "GET", quotes)).json()["total_count"] == 0
    meeting = await db_session.scalar(
        select(Meeting).where(Meeting.number == number).execution_options(populate_existing=True)
    )
    assert meeting is not None and meeting.transcript_status == "none"
    assert (await call(client, world, "author", "GET", f"{world.base}{number}/")).status_code == 200
    transcript = await call(client, world, "author", "GET", f"{world.base}{number}/passages/")
    assert "lighthouse" not in transcript.text
    row = await meeting_row(db_session, world, number)
    left = select(func.count()).select_from(Passage).where(Passage.conversation_id == row.id)
    assert await db_session.scalar(left) == 0

    assert await conversations.retention.too_old_to_import(db_session, row.id)
    # Its transcript cannot be imported again: it would go the next day.
    files = {"file": ("call.vtt", b"WEBVTT\n\n00:00:00.000 --> 00:00:04.000\n<v Alex>Again</v>\n", "text/vtt")}
    again = await call(client, world, "author", "POST", f"{world.base}{number}/transcript/", files=files)
    assert (again.status_code, again.json()["errors"][0]["code"]) == (422, "too_old_for_retention"), again.text


async def test_the_projects_days_count_for_its_chats(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await write(client, world, source, said("old", "The lighthouse", at=START), said("new", "The gate", at=START))
    world.project.settings = {**(world.project.settings or {}), "conversation_retention_days": 30}
    await db_session.commit()
    preview = await conversation_retention.preview(db_session, START + timedelta(days=60))
    [listed_chat] = preview.conversations
    assert (listed_chat.project_key, listed_chat.messages) == (world.project.key, 2)
    result = await conversation_retention.run_and_audit(db_session, preview.next_run_at)
    assert sum(result.messages.values()) == 2
    assert await stored(db_session, source) == []
