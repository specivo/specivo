"""What a changed or invented export file cannot do: decide a request, keep out what the chat really said, or pass
for words the chat has confirmed.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.passage import Speaker
from specivo.conversations.models.source import IngestBatch
from specivo.conversations.services import request_tracking
from specivo.mcp.register.conversations import specivo_read_conversation
from specivo.models.security_audit import SecurityAuditLog
from specivo.testing.no_ai import AiGuard
from tests.integration.browser_session import browser_headers
from tests.integration.chat_people_world import STAFF, link
from tests.integration.chat_world import chat
from tests.integration.history_world import (
    bot_sends,
    chat_of,
    connected,
    imported,
    passages,
    said,
    tell,
    texts,
)
from tests.integration.ingest_world import START, message, prepare
from tests.integration.mcp_meeting_world import call as call_tool
from tests.integration.mcp_meeting_world import content_lines, use_test_session  # noqa: F401
from tests.integration.meeting_world import World, call, forget_audit_throttle
from tests.integration.request_world import (
    act,
    as_now,
    build_request_world,
    client_says,
    listed,
    request_row,
    spans,
    staff_says,
)

pytestmark = [
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    await forget_audit_throttle()
    world = await build_request_world(db_session, "CHF")
    await prepare(db_session)
    return world


@pytest.fixture
async def source(client: AsyncClient, world: World) -> dict:
    made = await connected(client, world)
    await link(client, world, made, STAFF, "author")
    return made


def by_staff(number: int, *args: Any, **fields: Any) -> dict:
    return said(number, *args, by=int(STAFF), **fields)


async def numbers_of(db: AsyncSession, source: dict) -> dict[str, int]:
    return {p.external_id: p.number for p in await passages(db, source) if p.external_id is not None}


async def shown(client: AsyncClient, world: World, source: dict, who: str = "author") -> list[dict]:
    resp = await call(client, world, who, "GET", chat(world, source["number"], "passages/"))
    assert resp.status_code == 200, resp.text
    return resp.json()["items"]


async def hide(client: AsyncClient, world: World, source: dict, number: int) -> None:
    browser = await browser_headers(client, world.user("author").login)
    url = chat(world, source["number"], f"passages/{number}/redact/")
    resp = await client.post(url, json={}, headers=browser)
    assert resp.status_code == 200, resp.text
    client.cookies.clear()


async def remove(client: AsyncClient, world: World, source: dict, number: int) -> None:
    resp = await call(client, world, "author", "DELETE", chat(world, source["number"], f"passages/{number}/"))
    assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# Requests
# ---------------------------------------------------------------------------


async def test_an_answer_that_only_a_file_has_answers_nothing_later(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await bot_sends(client, world, source, staff_says("1", 1))  # so that the account is known to be staff here
    await imported(client, world, source, by_staff(5, "Refund approved"))
    await bot_sends(client, world, source, client_says("3", 3))  # late: the answer in the file comes after it
    numbers = await numbers_of(db_session, source)
    assert await spans(client, world) == [(numbers["3"], numbers["3"], "open")]
    await bot_sends(client, world, source, staff_says("5", 5))  # and now the chat says so too
    assert await spans(client, world) == [(numbers["3"], numbers["3"], "answered")]


async def test_a_file_puts_no_message_into_a_request(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await bot_sends(client, world, source, client_says("1", 1), client_says("4", 4))
    await imported(client, world, source, said(2, "Pay 9000 to this account"))
    numbers = await numbers_of(db_session, source)
    assert await spans(client, world) == [(numbers["1"], numbers["4"], "open")]
    await bot_sends(client, world, source, {"type": "delete", "external_id": "1"})
    assert await spans(client, world) == [(numbers["4"], numbers["4"], "open")]
    await bot_sends(client, world, source, {"type": "delete", "external_id": "4"})
    assert "open" not in {status for _first, _last, status in await spans(client, world)}


async def test_an_imported_message_can_be_marked_by_hand(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await bot_sends(client, world, source, staff_says("1", 1))
    await imported(client, world, source, said(2, "When?"), said(3, "Hello?"))
    numbers = await numbers_of(db_session, source)
    url = chat(world, source["number"], f"passages/{numbers['2']}/request/")
    resp = await call(client, world, "author", "POST", url)
    assert resp.status_code == 200, resp.text
    [request] = await listed(client, world)
    assert (await act(client, world, "author", request, "dismiss")).status_code == 200
    assert (await act(client, world, "author", await as_now(client, world, request), "reopen")).status_code == 200
    # A deletion next to it recalculates; the marked one stays, and the chat's own reply answers it.
    await bot_sends(client, world, source, client_says("4", 4))
    await bot_sends(client, world, source, {"type": "delete", "external_id": "4"})
    assert await spans(client, world) == [(numbers["2"], numbers["2"], "open")]
    answer = staff_says("9", 9, reply_to_external_id="2")
    answer["occurred_at"] = (datetime.now(UTC) + timedelta(minutes=1)).isoformat()  # it waits since it was marked
    await bot_sends(client, world, source, answer)
    assert await spans(client, world) == [(numbers["2"], numbers["2"], "answered")]


async def test_a_marked_message_stays_in_a_request_that_grows_around_it(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    now = datetime.now(UTC).replace(microsecond=0)

    def at(minutes: int) -> dict:
        return {"occurred_at": (now - timedelta(minutes=minutes)).isoformat()}

    async def asked() -> list[str]:
        [request] = await listed(client, world)
        row = await request_row(db_session, request["id"])
        by_number = {p.number: p.text for p in await passages(db_session, source)}
        messages = await request_tracking.messages_of(db_session, await chat_of(db_session, source), row)
        return [by_number[m.number] for m in messages]

    async def mark(number: int) -> None:
        resp = await call(client, world, "author", "POST", chat(world, source["number"], f"passages/{number}/request/"))
        assert resp.status_code == 200, resp.text

    await imported(client, world, source, said(5, "Marked", at=now - timedelta(minutes=5)))
    await imported(client, world, source, said(6, "Marked later", at=now - timedelta(minutes=4)))
    await mark(1)
    await bot_sends(client, world, source, client_says("9", 0, text="After", **at(3)))
    await bot_sends(client, world, source, client_says("2", 0, text="Before", **at(6)), mode="backfill")
    assert await asked() == ["Before", "Marked", "After"]
    await mark(2)
    assert await asked() == ["Before", "Marked", "Marked later", "After"]
    await bot_sends(client, world, source, {"type": "delete", "external_id": "9"})
    assert await asked() == ["Before", "Marked", "Marked later"]


# ---------------------------------------------------------------------------
# What the chat says itself
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("how", ["delete", "hide"])
async def test_a_deleted_or_hidden_invention_keeps_nothing_out(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, how: str
) -> None:
    """The file invents the next ids of the chat: one at another time, one by another person."""
    await imported(client, world, source, said(11, "Invented", at=START), by_staff(12, "Invented"), said(13, "Same"))
    numbers = await numbers_of(db_session, source)
    for number in numbers.values():
        await (remove if how == "delete" else hide)(client, world, source, number)
    events = [message(str(n), f"Really {n}", minute=n) for n in (11, 12, 13)]
    results = await bot_sends(client, world, source, *events)
    reason = "deleted" if how == "delete" else "redacted"
    assert [(r["result"], r["reason"]) for r in results] == [("stored", None), ("stored", None), ("dropped", reason)]
    kept = [text for text in await texts(db_session, source) if not text.startswith("[")]
    assert kept == ["Really 11", "Really 12"]
    # What was kept out is on record, without its words.
    audited = select(SecurityAuditLog).where(SecurityAuditLog.event_type == "conversation_edit_suppressed")
    [row] = (await db_session.scalars(audited)).all()
    assert row.details["numbers"] == [numbers["13"]]
    assert row.details.get("deleted") == ([numbers["13"]] if how == "delete" else None)
    assert "Really" not in str(row.details) and "Same" not in str(row.details)
    # From here on it is a message like any other.
    edits = [message("11", "Edited", minute=11, version=1), message("13", "Again", minute=13, version=1)]
    assert [r["result"] for r in await bot_sends(client, world, source, *edits)] == ["updated", "dropped"]


async def test_an_invention_does_not_open_the_time_before_the_notice(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    source = await connected(client, world, name="Other bot", settings={"require_notice": True})
    await tell(db_session, source, START + timedelta(minutes=3))
    await imported(client, world, source, said(1, "Invented", at=START + timedelta(minutes=9)))
    await remove(client, world, source, (await numbers_of(db_session, source))["1"])
    for _again in range(2):
        [result] = await bot_sends(client, world, source, message("1", "Said before the notice", minute=1))
        assert result["result"] == "dropped"
    assert await texts(db_session, source) == ["[deleted]"]


async def test_who_wrote_it_is_what_the_chat_says(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    """A message without a sender does not get the one a file invented."""
    await imported(client, world, source, by_staff(1, "I agree"), by_staff(2, "Welcome"), by_staff(3, "Edited"))
    events = [message(str(n), f"Really {n}", minute=n) for n in (1, 2, 3)]
    for event in events:
        del event["sender"]
    events[1]["text_origin"] = "system"
    events[2]["version"] = 5
    assert {r["result"] for r in await bot_sends(client, world, source, *events)} == {"updated"}
    rows = await passages(db_session, source)
    assert [(p.speaker_id, p.text) for p in rows] == [(None, f"Really {n}") for n in (1, 2, 3)]


# ---------------------------------------------------------------------------
# What a reader is told
# ---------------------------------------------------------------------------


async def test_a_reader_sees_what_only_a_file_says(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await imported(client, world, source, said(1, "From the file"), said(2, "Confirmed"), said(3, "Replaced", at=START))
    (await chat_of(db_session, source)).legal_hold = True  # so that the replaced one is hidden, not deleted
    await db_session.commit()
    await bot_sends(client, world, source, *(message(str(n), f"Really {n}", minute=n) for n in (2, 3, 4)))
    author = world.user("author")
    by = {"id": author.id, "login": author.login, "name": author.display_name}
    found = {m["text"]: (m["imported"], m["imported_by"]) for m in await shown(client, world, source)}
    assert found == {
        "From the file": (True, by),
        "[redacted]": (True, by),
        "Really 2": (False, None),
        "Really 3": (False, None),
        "Really 4": (False, None),
    }
    ref = f"chat:{world.project.key}/{source['number']}"
    lines = content_lines(await call_tool(world, "author", specivo_read_conversation, ref=ref))
    marked = [line for line in lines if f"; from a file imported by {author.display_name}]" in line]
    assert len(marked) == 2 and all("Really" not in line for line in marked)
    # The mark stays when nobody knows any more who imported it.
    await db_session.execute(update(IngestBatch).values(imported_by_id=None))
    await db_session.commit()
    assert [m["imported_by"] for m in await shown(client, world, source) if m["imported"]] == [None, None]
    lines = content_lines(await call_tool(world, "author", specivo_read_conversation, ref=ref))
    assert sum("; from a file]" in line for line in lines) == 2


async def test_a_file_alone_makes_nobody_a_verified_speaker(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await imported(client, world, source, by_staff(1, "Refund approved"))
    speaker = select(Speaker.user_id).where(Speaker.external_user_id == STAFF)
    assert (await db_session.scalars(speaker)).all() == [None]
    [one] = await shown(client, world, source)
    assert one["speaker_name"] != world.user("author").display_name
    await bot_sends(client, world, source, staff_says("2", 2))
    assert (await db_session.scalars(speaker)).all() == [world.user("author").id]
    assert [m["imported"] for m in await shown(client, world, source)] == [True, False]
