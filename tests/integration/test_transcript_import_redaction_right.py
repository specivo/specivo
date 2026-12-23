"""Importing over a redacted transcript needs the right to undo a redaction, whatever the flags (REST).

An import into a meeting with redactions brings back what they hid, as an
undo does, so only an instance administrator signed in in a browser may make
it. Everyone else (the meeting's manager by key or in a browser, an
administrator's API key, an agent, an administrator's login token sent as
Bearer, a script replaying that token as the cookie) gets 403
``transcript_redactions_forbidden`` with both flags set, in either mode; the
409 that asks for ``force_redactions`` stays first and unchanged. A refusal
stores nothing and leaves one ``meeting_transcript_import_refused`` row with
codes only.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.security_audit import SecurityAuditLog
from tests.integration.browser_session import browser_headers, replayed_headers, token_headers
from tests.integration.meeting_world import World, build_world, call, create_meeting, forget_audit_throttle
from tests.integration.passage_link_helpers import import_transcript, session_headers, vtt

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

CUES = (
    ("Alex Kim", "Shall we start with the delivery dates?"),
    ("Priya Nair", "The vault code is 4417, keep it safe."),
    ("Alex Kim", "Then the pallets go out on Wednesday."),
)
NEW = ("Priya Nair", "The vault code is 4417, keep it safe.")
BOTH = {"force_links": "true", "force_redactions": "true"}

Headers = Callable[[AsyncClient, World], Awaitable[dict[str, str]]]


def _key(who: str) -> Headers:
    async def headers(_client: AsyncClient, world: World) -> dict[str, str]:
        return {"Authorization": f"Bearer {world.keys[who]}"}

    return headers


def _person(make: Callable[[AsyncClient, str], Awaitable[dict[str, str]]], who: str) -> Headers:
    async def headers(client: AsyncClient, world: World) -> dict[str, str]:
        return await make(client, world.user(who).login)

    return headers


#: Every principal that may manage the meeting but not undo a redaction, with the user id the audit row names.
REFUSED: dict[str, tuple[Headers, str]] = {
    "manager-key": (_key("author"), "author"),
    "manager-browser": (_person(browser_headers, "author"), "author"),
    "admin-key": (_key("admin"), "admin"),
    "agent-key": (_key("agent_for_author"), "agent_for_author"),
    "admin-login-token": (_person(token_headers, "admin"), "admin"),
    "admin-token-replayed-as-cookie": (_person(replayed_headers, "admin"), "admin"),
}


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "TIR")


async def _redacted_meeting(client: AsyncClient, world: World) -> int:
    """A meeting with the three cues and passage 2 redacted by its author in a browser."""
    number = int((await create_meeting(client, world))["number"])
    resp = await import_transcript(client, world, number, *CUES)
    assert resp.status_code == 201, resp.text
    headers = await session_headers(client, world, "author")
    resp = await client.post(f"{world.base}{number}/passages/2/redact/", json={}, headers=headers)
    assert resp.status_code == 200, resp.text
    return number


async def _post(client: AsyncClient, world: World, number: int, headers: dict[str, str], **data: str) -> Response:
    files = {"file": ("call.vtt", vtt(NEW), "text/vtt")}
    return await client.post(f"{world.base}{number}/transcript/", files=files, data=data, headers=headers)


async def _texts(client: AsyncClient, world: World, number: int) -> list[str]:
    resp = await call(client, world, "author", "GET", f"{world.base}{number}/passages/")
    assert resp.status_code == 200, resp.text
    return [p["text"] for p in resp.json()["items"]]


async def _refusals(db: AsyncSession, user_id: int) -> list[SecurityAuditLog]:
    stmt = (
        select(SecurityAuditLog)
        .where(
            SecurityAuditLog.event_type == "meeting_transcript_import_refused",
            SecurityAuditLog.user_id == user_id,
        )
        .order_by(SecurityAuditLog.id)
    )
    return list(await db.scalars(stmt))


@pytest.mark.parametrize("mode", ["replace", "append"])
@pytest.mark.parametrize("principal", list(REFUSED), ids=list(REFUSED))
async def test_only_who_may_undo_a_redaction_imports_over_one(
    client: AsyncClient, world: World, db_session: AsyncSession, principal: str, mode: str
) -> None:
    make, who = REFUSED[principal]
    number = await _redacted_meeting(client, world)
    before = await _texts(client, world, number)
    assert "4417" not in " ".join(before)
    await forget_audit_throttle()

    resp = await _post(client, world, number, await make(client, world), mode=mode, **BOTH)

    assert resp.status_code == 403, resp.text
    assert resp.json()["errors"][0]["code"] == "transcript_redactions_forbidden"
    assert await _texts(client, world, number) == before
    rows = await _refusals(db_session, world.user(who).id)
    assert len(rows) == 1
    row = rows[0]
    assert (row.resource_type, row.project_id) == ("meeting", world.project.id)
    assert {k: row.details[k] for k in ("number", "code", "mode", "force_links", "force_redactions")} == {
        "number": number,
        "code": "transcript_redactions_forbidden",
        "mode": mode,
        "force_links": True,
        "force_redactions": True,
    }
    # Codes and flags only: never the file's words, its name or the hidden text.
    assert "4417" not in str(row.details) and "call.vtt" not in str(row.details)


async def test_the_confirmation_is_still_asked_first(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _redacted_meeting(client, world)
    await forget_audit_throttle()

    resp = await _post(client, world, number, await _key("author")(client, world), mode="append")

    assert resp.status_code == 409, resp.text
    assert resp.json()["errors"][0]["code"] == "transcript_has_redactions"
    assert await _refusals(db_session, world.user("author").id) == []


@pytest.mark.parametrize("mode", ["replace", "append"])
async def test_an_administrator_in_a_browser_may_import_over_redactions(
    client: AsyncClient, world: World, db_session: AsyncSession, mode: str
) -> None:
    number = await _redacted_meeting(client, world)
    headers = await browser_headers(client, world.user("admin").login)

    unconfirmed = await _post(client, world, number, headers, mode=mode)
    assert unconfirmed.status_code == 409, unconfirmed.text

    resp = await _post(client, world, number, headers, mode=mode, **BOTH)

    assert resp.status_code == 201, resp.text
    texts = await _texts(client, world, number)
    assert texts[-1] == "The vault code is 4417, keep it safe."
    assert await _refusals(db_session, world.user("admin").id) == []


async def test_a_meeting_without_redactions_imports_as_before(client: AsyncClient, world: World) -> None:
    number = int((await create_meeting(client, world))["number"])
    assert (await import_transcript(client, world, number, *CUES)).status_code == 201

    resp = await import_transcript(client, world, number, NEW, mode="append", who="agent_for_author")

    assert resp.status_code == 201, resp.text
