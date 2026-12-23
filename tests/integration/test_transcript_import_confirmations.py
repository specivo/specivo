"""Transcript import over REST: removing links and bringing back redacted text are confirmed separately.

A replace that removes linked passages needs ``force_links``; an import into
a transcript with redactions needs ``force_redactions``. Neither flag stands
in for the other, every 409 names the flags still missing in
``details.confirmations``, and the old single ``force`` is refused by name.
An import that goes ahead over redactions is made by the instance
administrator in a browser, the only one who may
(``test_transcript_import_redaction_right``).
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.meeting import Meeting
from specivo.models.passage_link import PassageLink
from specivo.models.security_audit import SecurityAuditLog
from specivo.testing.conftest_base import only_own_audit_rows
from tests.integration.browser_session import browser_headers
from tests.integration.meeting_world import World, add_issue, build_world, call, create_meeting
from tests.integration.passage_link_helpers import import_transcript, link, session_headers, vtt

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

CUES = (
    ("Alex Kim", "Shall we start with the delivery dates?"),
    ("Priya Nair", "The vault code is 4417, keep it safe."),
    ("Alex Kim", "Then the pallets go out on Wednesday."),
)
NEW = ("Alex Kim", "A fresh first line.")
LINKS = {"code": "transcript_has_links", "flag": "force_links"}
REDACTIONS = {"code": "transcript_has_redactions", "flag": "force_redactions"}


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "TIC")


async def _meeting(client: AsyncClient, world: World, *, linked: bool, redacted: bool, db: AsyncSession) -> int:
    """A meeting with the three cues; passage 1 linked to an issue and passage 2 redacted, as asked."""
    number = int((await create_meeting(client, world))["number"])
    resp = await import_transcript(client, world, number, *CUES)
    assert resp.status_code == 201, resp.text
    if linked:
        await add_issue(db, world, "Delivery")
        key = f"{world.project.key}-{world.issues['Delivery'].sequence_number}"
        assert (await link(client, world, "author", number, 1, key)).status_code == 201
    if redacted:
        headers = await session_headers(client, world, "author")
        resp = await client.post(f"{world.base}{number}/passages/2/redact/", json={}, headers=headers)
        assert resp.status_code == 200, resp.text
    return number


async def _as_admin(client: AsyncClient, world: World, number: int, *cues: tuple[str, str], **data: str) -> Response:
    """An import by the instance administrator signed in in a browser: who may import over redactions."""
    headers = await browser_headers(client, world.user("admin").login)
    files = {"file": ("call.vtt", vtt(*cues), "text/vtt")}
    return await client.post(f"{world.base}{number}/transcript/", files=files, data=data, headers=headers)


def _error(resp: Response) -> dict:
    return resp.json()["errors"][0]


async def _texts(client: AsyncClient, world: World, number: int) -> list[str]:
    resp = await call(client, world, "author", "GET", f"{world.base}{number}/passages/")
    return [p["text"] for p in resp.json()["items"]]


async def _link_count(db: AsyncSession, world: World, number: int) -> int:
    """The passage links of meeting *number*'s transcript."""
    conversation_id = await db.scalar(
        select(Meeting.conversation_id).where(Meeting.project_id == world.project.id, Meeting.number == number)
    )
    stmt = select(func.count()).select_from(PassageLink).where(PassageLink.conversation_id == conversation_id)
    return int(await db.scalar(stmt) or 0)


@pytest.mark.parametrize(
    ("flags", "code", "needed"),
    [
        ({}, "transcript_needs_confirmation", [REDACTIONS, LINKS]),
        ({"force_links": "true"}, "transcript_has_redactions", [REDACTIONS]),
        ({"force_redactions": "true"}, "transcript_has_links", [LINKS]),
    ],
    ids=["neither", "links-only", "redactions-only"],
)
async def test_a_replace_of_a_linked_redacted_transcript_names_every_missing_flag(
    client: AsyncClient, world: World, db_session: AsyncSession, flags: dict, code: str, needed: list
) -> None:
    number = await _meeting(client, world, linked=True, redacted=True, db=db_session)
    before = await _texts(client, world, number)

    resp = await import_transcript(client, world, number, NEW, **flags)

    assert resp.status_code == 409, resp.text
    error = _error(resp)
    assert error["code"] == code
    assert error["details"] == {"confirmations": needed}
    for item in needed:
        assert f"{item['flag']}=true" in error["message"]
    assert await _texts(client, world, number) == before
    assert await _link_count(db_session, world, number) == 1


async def test_both_flags_replace_a_linked_redacted_transcript_and_the_audit_row_records_them(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world, linked=True, redacted=True, db=db_session)

    resp = await _as_admin(client, world, number, NEW, force_links="true", force_redactions="true")

    assert resp.status_code == 201, resp.text
    assert await _texts(client, world, number) == ["A fresh first line."]
    assert await _link_count(db_session, world, number) == 0
    details = (
        await db_session.scalars(
            only_own_audit_rows(
                select(SecurityAuditLog.details)
                .where(SecurityAuditLog.event_type == "meeting_transcript_imported")
                .order_by(SecurityAuditLog.id.desc())
                .limit(1)
            )
        )
    ).one()
    assert (details["force_links"], details["force_redactions"]) == (True, True)
    assert "force" not in details


@pytest.mark.parametrize(
    ("linked", "redacted", "flags"),
    [
        (True, False, {"force_links": "true"}),
        (False, True, {"force_redactions": "true"}),
        (False, False, {}),
    ],
    ids=["links-alone", "redactions-alone", "nothing-to-confirm"],
)
async def test_the_one_flag_a_replace_needs_is_enough(
    client: AsyncClient, world: World, db_session: AsyncSession, linked: bool, redacted: bool, flags: dict
) -> None:
    number = await _meeting(client, world, linked=linked, redacted=redacted, db=db_session)
    other = {"force_links": "true"} if redacted else {"force_redactions": "true"}

    if linked or redacted:
        # The other flag alone is refused with the code of the one needed.
        wrong = await import_transcript(client, world, number, NEW, **other)
        assert wrong.status_code == 409, wrong.text
        assert _error(wrong)["details"]["confirmations"] == [LINKS if linked else REDACTIONS]

    importer = _as_admin if redacted else import_transcript
    resp = await importer(client, world, number, NEW, **flags)
    assert resp.status_code == 201, resp.text
    assert await _texts(client, world, number) == ["A fresh first line."]


async def test_an_append_keeps_the_links_and_needs_only_the_redactions_flag(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world, linked=True, redacted=True, db=db_session)

    refused = await import_transcript(client, world, number, NEW, mode="append", force_links="true")
    assert refused.status_code == 409 and _error(refused)["code"] == "transcript_has_redactions", refused.text

    resp = await _as_admin(client, world, number, NEW, mode="append", force_redactions="true")
    assert resp.status_code == 201, resp.text
    assert await _link_count(db_session, world, number) == 1


async def test_the_old_force_flag_is_refused_by_name(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number = await _meeting(client, world, linked=True, redacted=False, db=db_session)
    path = f"{world.base}{number}/transcript/"

    multipart = await import_transcript(client, world, number, NEW, force="true")
    assert multipart.status_code == 422, multipart.text
    assert _error(multipart)["field"] == "force"
    assert "force_links" in _error(multipart)["message"]

    body = {"content": vtt(NEW).decode(), "force": True}
    as_json = await call(client, world, "author", "POST", path, json=body)
    assert as_json.status_code == 422, as_json.text
    assert _error(as_json)["field"] == "force"
    assert await _link_count(db_session, world, number) == 1


async def test_json_takes_the_two_flags_too(client: AsyncClient, world: World, db_session: AsyncSession) -> None:
    number = await _meeting(client, world, linked=True, redacted=True, db=db_session)
    path = f"{world.base}{number}/transcript/"
    body = {"content": vtt(NEW).decode(), "force_links": True}

    refused = await call(client, world, "author", "POST", path, json=body)
    assert refused.status_code == 409 and _error(refused)["code"] == "transcript_has_redactions", refused.text

    headers = await browser_headers(client, world.user("admin").login)
    done = await client.post(path, json={**body, "force_redactions": True}, headers=headers)
    assert done.status_code == 201, done.text
