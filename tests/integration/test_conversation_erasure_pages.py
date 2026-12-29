"""Administration → Conversations → Erasure requests: pick a person, look, type the phrase, read the report.

The report and the list hold no name and no word. ``serial``: messages need
the chat partitions.
"""

from __future__ import annotations

import html
import re
from datetime import timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.erasure import ErasureRequest
from specivo.conversations.models.identity import ChatIdentity
from specivo.conversations.models.passage import Passage
from specivo.models.meeting import ExternalParticipant, Meeting
from specivo.services import conversation_erasure
from specivo.testing.no_ai import AiGuard
from tests.integration.admin_pages_world import ADMIN, Browser, frame_is_whole
from tests.integration.chat_people_world import CLIENT, STAFF, link
from tests.integration.conversation_search_world import meeting_row, meeting_with, write
from tests.integration.ingest_world import conversation_of, message, stored
from tests.integration.meeting_world import World, call, forget_audit_throttle
from tests.integration.request_world import build_request_world, with_staff

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

ERASURE = ADMIN + "erasure/"
NAME = "Dana Zanzibar"
WORDS = "The lighthouse code is 7731"


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    await forget_audit_throttle()
    return await build_request_world(db_session, "CEP")


@pytest.fixture
async def source(client: AsyncClient, world: World, db_session: AsyncSession) -> dict:
    made = await with_staff(client, db_session, world)
    sender = {"external_user_id": CLIENT, "display_name": NAME, "username": "dana_z"}
    await write(
        client,
        world,
        made,
        message("e1", WORDS, minute=1, sender=sender),
        message("e2", "It stays", minute=2, sender={"external_user_id": "777", "display_name": "Sam Lee"}),
    )
    return made


@pytest.fixture
def browser(client: AsyncClient, world: World) -> Browser:
    return Browser(client, world)


async def _token(db: AsyncSession, account: str = CLIENT) -> str:
    found = await db.scalar(select(ChatIdentity.id).where(ChatIdentity.external_user_id == account))
    assert found is not None
    return f"a:{found}"


async def _asked(browser: Browser, db: AsyncSession, **data: object) -> str:
    """The page of a new request for the client's account."""
    return await browser.saved("admin", ERASURE, people=[await _token(db)], **data)


async def _texts(db: AsyncSession) -> list[str]:
    return list(await db.scalars(select(Passage.text).order_by(Passage.number)))


async def _hold(db: AsyncSession, source: dict, held: bool) -> None:
    chat = await conversation_of(db, source)
    assert chat is not None
    await db.execute(update(Conversation).where(Conversation.id == chat.id).values(legal_hold=held))
    await db.commit()


async def test_the_whole_way_from_the_search_to_the_report(
    db_session: AsyncSession, browser: Browser, source: dict
) -> None:
    assert 'data-testid="erasure-empty"' in await browser.page("admin", ERASURE)
    [found] = (await browser.get("admin", ERASURE + "people/?q=zanzibar")).json()
    assert found["id"] == await _token(db_session)
    assert found["name"] == f"{NAME} (@dana_z)"

    where = await browser.saved("admin", ERASURE, people=[found["id"]], block="1")
    request_id = int(where.rstrip("/").rsplit("/", 1)[1])
    page = await browser.page("admin", where)
    assert NAME in page
    assert "Messages and passages of a transcript: 1, in conversations: 1." in page
    assert f"Type <strong>ERASE {request_id}</strong> to confirm" in page
    assert WORDS not in page
    assert WORDS in await _texts(db_session)

    for typed in ("", "ERASE", f"erase {request_id}", f"ERASE {request_id + 1}"):
        refused = await browser.post("admin", where + "confirm/", phrase=typed)
        assert refused.status_code == 422, typed
        assert 'data-testid="erasure-phrase-error"' in refused.text
        assert frame_is_whole(refused.text)
    assert (await db_session.get_one(ErasureRequest, request_id)).status == "preview"
    assert WORDS in await _texts(db_session)

    assert await browser.saved("admin", where + "confirm/", phrase=f"ERASE {request_id}") == where
    page = await browser.page("admin", where)
    assert 'data-status="running"' in page
    assert "hx-trigger" in page
    asked = re.search(r'hx-get="([^"]+)"', page)
    assert asked
    same = await browser.get("admin", asked[1])
    assert (same.status_code, same.text) == (204, "")
    await conversation_erasure.run(db_session)
    assert await _texts(db_session) == ["[erased]", "It stays"]

    page = await browser.page("admin", where)
    part = await browser.page("admin", where + "?part=report")
    listed = await browser.page("admin", ERASURE)
    for shown in (page, part):
        assert 'data-testid="erasure-erased">1<' in shown
        assert "hx-trigger" not in shown[shown.index("erasure-report") :]
    assert "<html" not in part
    for shown in (page, part, listed):
        assert "zanzibar" not in shown.lower()
        assert "dana_z" not in shown
        assert "lighthouse" not in shown
    assert re.search(rf'data-request="{request_id}">.*?data-status="done"', listed, re.DOTALL)
    assert (await browser.post("admin", where + "confirm/", phrase=f"ERASE {request_id}")).status_code == 409


async def test_a_legal_hold_stops_it_and_is_named(db_session: AsyncSession, browser: Browser, source: dict) -> None:
    where = await _asked(browser, db_session)
    await _hold(db_session, source, True)
    assert "On legal hold" in await browser.page("admin", where)
    phrase = f"ERASE {where.rstrip('/').rsplit('/', 1)[1]}"
    refused = await browser.post("admin", where + "confirm/", phrase=phrase)
    assert refused.status_code == 409
    assert 'data-testid="erasure-held"' in refused.text
    assert f"Chat {browser.world.project.key}/" in refused.text
    assert WORDS in await _texts(db_session)
    await _hold(db_session, source, False)
    await browser.saved("admin", where + "confirm/", phrase=phrase)


async def test_an_old_preview_is_made_again_with_the_same_people(
    db_session: AsyncSession, browser: Browser, source: dict
) -> None:
    where = await _asked(browser, db_session, block="1")
    request_id = int(where.rstrip("/").rsplit("/", 1)[1])
    old = ErasureRequest.created_at - timedelta(hours=25)
    await db_session.execute(update(ErasureRequest).values(created_at=old))
    await db_session.commit()
    page = await browser.page("admin", where)
    assert 'data-testid="erasure-expired"' in page
    assert 'data-testid="erasure-phrase"' not in page
    refused = await browser.post("admin", where + "confirm/", phrase=f"ERASE {request_id}")
    assert refused.status_code == 409
    again = re.search(r'href="(/admin/conversations/erasure/new/\?[^"]+)"', page)
    assert again
    form = await browser.page("admin", again[1])
    assert NAME in form
    assert re.search(r'name="block"[^>]* checked', form)


async def test_nobody_picked_or_a_made_up_person_is_refused(
    db_session: AsyncSession, browser: Browser, source: dict
) -> None:
    for people in ([], ["a:999999999"], ["p:999999999"], ["x:1"], ["a:0"], ["a:99999999999999999999"]):
        refused = await browser.post("admin", ERASURE, people=people)
        assert refused.status_code == 422, people
        assert 'data-testid="erasure-people-error"' in refused.text
    assert await db_session.scalar(select(func.count()).select_from(ErasureRequest)) == 0


async def test_an_account_of_a_user_is_shown_as_one_and_refused(
    db_session: AsyncSession, browser: Browser, source: dict
) -> None:
    token = await _token(db_session, STAFF)
    found = (await browser.get("admin", f"{ERASURE}people/?q={STAFF}")).json()
    assert "linked to a user" in next(row for row in found if row["id"] == token)["note"]
    refused = await browser.post("admin", ERASURE, people=[token])
    assert refused.status_code == 422
    assert "linked to a user" in html.unescape(refused.text)


async def test_an_account_linked_since_the_preview_is_said_on_its_page(
    db_session: AsyncSession, browser: Browser, source: dict
) -> None:
    where = await _asked(browser, db_session)
    await link(browser.client, browser.world, source, CLIENT, "member")
    page = await browser.page("admin", where)
    assert 'data-testid="erasure-problem"' in page
    assert 'data-testid="erasure-phrase"' not in page


async def test_a_person_without_an_account_and_the_recording_that_stays(
    client: AsyncClient, world: World, db_session: AsyncSession, browser: Browser
) -> None:
    guest = ExternalParticipant(project_id=world.project.id, name="Olga Harbour", organisation="Harbour Lines")
    db_session.add(guest)
    await db_session.commit()
    [found] = (await browser.get("admin", ERASURE + "people/?q=olga")).json()
    assert found["id"] == f"p:{guest.id}"
    number = await meeting_with(client, world, ("Olga", "The secret berth is nine"))
    speakers = f"{world.base}{number}/speakers/"
    [speaker] = (await call(client, world, "author", "GET", speakers)).json()["items"]
    body = {"external_participant_id": guest.id}
    mapped = await call(client, world, "author", "PATCH", f"{speakers}{speaker['id']}/", json=body)
    assert mapped.status_code == 200, mapped.text
    meeting = (await meeting_row(db_session, world, number)).id
    recording = "https://media.example.com/berth.mp4"
    await db_session.execute(update(Meeting).where(Meeting.conversation_id == meeting).values(media_url=recording))
    await db_session.commit()

    where = await browser.saved("admin", ERASURE, people=[found["id"]])
    page = await browser.page("admin", where)
    assert "Olga Harbour" in page
    assert "secret berth" not in page
    await browser.saved("admin", where + "confirm/", phrase=f"ERASE {where.rstrip('/').rsplit('/', 1)[1]}")
    await conversation_erasure.run(db_session)
    page = await browser.page("admin", where)
    assert 'data-status="done"' in page
    assert 'data-testid="erasure-recording"' in page
    assert "Olga" not in page
    kept = await db_session.scalar(select(Meeting.media_url).where(Meeting.conversation_id == meeting))
    assert kept == recording


async def test_an_erasure_that_failed_offers_the_phrase_again(
    db_session: AsyncSession, browser: Browser, source: dict
) -> None:
    """Also in the part a page left open asks for, and only then."""
    where = await _asked(browser, db_session)
    phrase = f"ERASE {where.rstrip('/').rsplit('/', 1)[1]}"
    await browser.saved("admin", where + "confirm/", phrase=phrase)
    twice = await browser.post("admin", where + "confirm/", phrase=phrase)
    assert twice.status_code == 409
    assert 'data-testid="erasure-problem"' in twice.text
    assert 'data-testid="erasure-phrase"' not in twice.text
    await db_session.execute(update(ErasureRequest).values(status="failed", error="conversation_on_hold"))
    await db_session.commit()
    for url in (where, where + "?part=report"):
        page = await browser.page("admin", url)
        assert 'data-testid="erasure-phrase"' in page
        assert "hx-trigger" not in page[page.index("erasure-report") :]


async def test_an_unknown_request_is_not_found(browser: Browser) -> None:
    assert (await browser.get("admin", ERASURE + "999999/")).status_code == 404
    assert (await browser.post("admin", ERASURE + "999999/confirm/", phrase="ERASE 999999")).status_code == 404


async def test_a_picked_account_is_offered_beside_others_of_its_page(
    db_session: AsyncSession, browser: Browser, source: dict
) -> None:
    """The search goes through the accounts, then through the people without one, a page at a time."""
    db_session.add_all([ExternalParticipant(project_id=browser.world.project.id, name=f"Person {n}") for n in range(3)])
    await db_session.commit()
    seen: list[str] = []
    for offset in range(0, 40, 2):
        rows = (await browser.get("admin", f"{ERASURE}people/?limit=2&offset={offset}")).json()
        seen += [row["id"] for row in rows]
        if len(rows) < 2:
            break
    accounts = await db_session.scalar(select(func.count()).select_from(ChatIdentity))
    people = await db_session.scalar(select(func.count()).select_from(ExternalParticipant))
    assert len(seen) == len(set(seen)) == (accounts or 0) + (people or 0)
    assert len(await stored(db_session, source)) == 2
