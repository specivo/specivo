"""Administration → Conversations → Recording notice: the two settings, a preview, publishing, chats out of date."""

from __future__ import annotations

import html
import re

import pytest
from httpx import AsyncClient
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.notice import NoticeText
from specivo.testing.no_ai import AiGuard
from tests.integration.admin_pages_world import ADMIN, Browser, frame_is_whole
from tests.integration.chat_world import create_chat
from tests.integration.ingest_world import START, build_ingest_world, connect, conversation_of, create_source
from tests.integration.meeting_world import World, forget_audit_throttle

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

NOTICE = ADMIN + "notice/"
DETAILS = {"organisation": "ACME Ltd", "contact": "privacy@example.com"}


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    await forget_audit_throttle()
    return await build_ingest_world(db_session, "CNP")


@pytest.fixture
def browser(client: AsyncClient, world: World) -> Browser:
    return Browser(client, world)


async def _active(db: AsyncSession, language: str = "en") -> NoticeText:
    row = await db.scalar(
        select(NoticeText)
        .where(NoticeText.language == language, NoticeText.active)
        .execution_options(populate_existing=True)
    )
    assert row is not None
    return row


async def _told(client: AsyncClient, world: World, db: AsyncSession, version: int) -> Conversation:
    """A connected chat whose bot posted *version* of the English text."""
    source = await create_source(client, world)
    await connect(client, world, source)
    chat = await conversation_of(db, source)
    assert chat is not None
    await db.execute(
        update(Conversation)
        .where(Conversation.id == chat.id)
        .values(
            notice_language="en",
            notice_version=version,
            notice_external_id="n1",
            notice_posted_at=START,
            first_notice_at=START,
        )
    )
    await db.commit()
    return chat


def _out_of_date(page: str) -> int:
    found = re.search(r'data-language="en">.*?data-testid="notice-text-out-of-date">(\d+)<', page, re.DOTALL)
    assert found
    return int(found[1])


async def test_the_page_warns_until_both_settings_are_there(browser: Browser) -> None:
    assert 'data-testid="notice-incomplete"' in await browser.page("admin", NOTICE)
    refused = await browser.post("admin", NOTICE + "details/", organisation="ACME Ltd", contact=" ")
    assert refused.status_code == 422
    assert 'id="notice-contact-error"' in refused.text
    assert 'value="ACME Ltd"' in refused.text
    assert frame_is_whole(refused.text)
    page = await browser.page("admin", await browser.saved("admin", NOTICE + "details/", **DETAILS))
    assert 'data-testid="notice-incomplete"' not in page
    assert 'data-testid="notice-saved"' in page
    assert 'value="privacy@example.com"' in page


async def test_a_preview_is_filled_in_and_publishes_nothing(db_session: AsyncSession, browser: Browser) -> None:
    await browser.saved("admin", NOTICE + "details/", **DETAILS)
    before = (await _active(db_session)).version
    typed = "[organisation] records this chat. Ask [contact]."
    resp = await browser.post("admin", NOTICE + "en/", text=typed, action="preview")
    assert resp.status_code == 200, resp.text
    page = html.unescape(resp.text)
    assert "ACME Ltd records this chat. Ask privacy@example.com.</div>" in page
    assert f">{typed}</textarea>" in page
    assert (await _active(db_session)).version == before


async def test_a_preview_says_when_a_setting_is_missing(browser: Browser) -> None:
    resp = await browser.post("admin", NOTICE + "en/", text="Ask [contact].", action="preview")
    assert 'data-testid="notice-preview-missing"' in resp.text


async def test_a_text_is_shown_as_text(browser: Browser) -> None:
    resp = await browser.post("admin", NOTICE + "en/", text="<script>alert(1)</script>", action="preview")
    assert "<script>alert(1)</script>" not in resp.text
    assert "&lt;script&gt;" in resp.text


async def test_publishing_raises_the_count_of_chats_out_of_date(
    client: AsyncClient, world: World, db_session: AsyncSession, browser: Browser
) -> None:
    await browser.saved("admin", NOTICE + "details/", **DETAILS)
    await _told(client, world, db_session, (await _active(db_session)).version)
    await create_chat(client, world)  # nobody records it: it is not counted as told or untold
    page = await browser.page("admin", NOTICE)
    assert _out_of_date(page) == 0
    assert 'data-testid="notice-out-of-date"' not in page
    assert "1 chat was told in this language" in await browser.page("admin", NOTICE + "en/")

    where = await browser.saved("admin", NOTICE + "en/", text="[organisation] records you.", action="publish")
    assert 'data-testid="notice-published"' in await browser.page("admin", where)
    page = await browser.page("admin", NOTICE)
    assert _out_of_date(page) == 1
    assert 'data-testid="notice-out-of-date"' in page
    assert (await _active(db_session)).filled_text == "ACME Ltd records you."


async def test_a_changed_setting_makes_the_chats_out_of_date_too(
    client: AsyncClient, world: World, db_session: AsyncSession, browser: Browser
) -> None:
    await browser.saved("admin", NOTICE + "details/", **DETAILS)
    await _told(client, world, db_session, (await _active(db_session)).version)
    await browser.saved("admin", NOTICE + "details/", organisation="ACME Group", contact=DETAILS["contact"])
    assert _out_of_date(await browser.page("admin", NOTICE)) == 1


async def test_an_archived_chat_is_not_counted(
    client: AsyncClient, world: World, db_session: AsyncSession, browser: Browser
) -> None:
    await browser.page("admin", NOTICE)
    chat = await _told(client, world, db_session, 0)
    assert _out_of_date(await browser.page("admin", NOTICE)) == 1
    await db_session.execute(update(Conversation).where(Conversation.id == chat.id).values(status="archived"))
    await db_session.commit()
    assert _out_of_date(await browser.page("admin", NOTICE)) == 0


async def test_the_same_text_is_no_new_version(db_session: AsyncSession, browser: Browser) -> None:
    await browser.page("admin", NOTICE)
    now = await _active(db_session)
    where = await browser.saved("admin", NOTICE + "en/", text=now.text, action="publish")
    assert 'data-testid="notice-same"' in await browser.page("admin", where)
    assert (await _active(db_session)).version == now.version


@pytest.mark.parametrize("typed", ["", "   ", "Ask [Contact].", "x" * 2001])
async def test_a_refused_text_says_why_and_stays_typed(db_session: AsyncSession, browser: Browser, typed: str) -> None:
    await browser.page("admin", NOTICE)
    before = (await _active(db_session)).version
    resp = await browser.post("admin", NOTICE + "en/", text=typed, action="publish")
    assert resp.status_code == 422
    assert 'data-testid="notice-text-error"' in resp.text
    assert f"{typed}</textarea>" in resp.text
    assert (await _active(db_session)).version == before


async def test_a_text_in_a_new_language(db_session: AsyncSession, browser: Browser) -> None:
    where = await browser.saved_get("admin", NOTICE + "add/?language=PT_br")
    assert where == NOTICE + "pt-br/"
    assert 'data-testid="notice-versions-empty"' in await browser.page("admin", where)
    await browser.saved("admin", where, text="Gravamos esta conversa.", action="publish")
    assert (await _active(db_session, "pt-br")).version == 1
    for wrong in ("", "Thai language", "x"):
        refused = await browser.get("admin", f"{NOTICE}add/?language={wrong}")
        assert refused.status_code == 422, wrong
        assert 'data-testid="notice-language-error"' in refused.text
    assert (await browser.get("admin", NOTICE + "Not-A-Code/")).status_code == 404
