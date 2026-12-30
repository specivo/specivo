"""Administration → Conversations → Retention and storage: what the page says goes is what the run takes.

``serial``: a message needs the chat partitions.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.conversation import Conversation
from specivo.conversations.models.passage import Passage
from specivo.conversations.services import retention_run
from specivo.core.config import get_settings
from specivo.services import conversation_partitions, conversation_retention
from specivo.testing.no_ai import AiGuard
from tests.integration.admin_pages_world import ADMIN, Browser
from tests.integration.conversation_search_world import write
from tests.integration.ingest_world import conversation_of, message, prepare
from tests.integration.meeting_world import World, forget_audit_throttle
from tests.integration.request_world import build_request_world, client_says, with_staff

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

RETENTION = ADMIN + "retention/"
#: The messages are of December 2026; with 24 months they are past their time then.
LATER = datetime(2029, 2, 10, 3, 20, tzinfo=UTC)


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard, monkeypatch: pytest.MonkeyPatch) -> World:
    await forget_audit_throttle()
    monkeypatch.setattr(get_settings(), "conversation_retention_chat_months", 24)
    monkeypatch.setattr(retention_run, "RETRY_AFTER", ())
    conversation_partitions.forget_status()
    return await build_request_world(db_session, "CRP")


@pytest.fixture
async def source(client: AsyncClient, world: World, db_session: AsyncSession) -> dict:
    made = await with_staff(client, db_session, world)
    await prepare(db_session)
    await write(client, world, made, client_says("q1", 1, text="The lighthouse code"), message("q2", "Fog", minute=2))
    return made


@pytest.fixture
def browser(client: AsyncClient, world: World) -> Browser:
    return Browser(client, world)


@pytest.fixture
def in_2029(monkeypatch: pytest.MonkeyPatch) -> None:
    """The page works out the run of that day."""
    monkeypatch.setattr(conversation_retention, "next_run", lambda _now: LATER)


def _promised(page: str) -> int:
    found = re.search(r'data-testid="retention-summary">\s*(\d+) messages? (?:is|are) deleted', page)
    return int(found[1]) if found else 0


async def _messages(db: AsyncSession) -> int:
    return int(await db.scalar(select(func.count()).select_from(Passage)) or 0)


async def test_the_dry_run_is_what_the_task_then_removes(
    db_session: AsyncSession, browser: Browser, source: dict, in_2029: None
) -> None:
    before = await _messages(db_session)
    page = await browser.page("admin", RETENTION)
    promised = _promised(page)
    assert promised == before > 0
    assert 'data-action="drop"' in page
    assert "lighthouse" not in page
    result = await conversation_retention.run_and_audit(db_session, LATER)
    await db_session.commit()
    assert before - await _messages(db_session) == promised
    assert not result.failures
    assert _promised(await browser.page("admin", RETENTION)) == 0


async def test_single_messages_of_a_chat_with_fewer_days_are_listed_and_go(
    db_session: AsyncSession, browser: Browser, source: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The month stays: only what is older than the chat's own days goes."""
    january = datetime(2027, 1, 5, 3, 20, tzinfo=UTC)
    monkeypatch.setattr(conversation_retention, "next_run", lambda _now: january)
    chat = await conversation_of(db_session, source)
    assert chat is not None
    await db_session.execute(
        update(Conversation).where(Conversation.id == chat.id).values(conversation_retention_days=30)
    )
    await db_session.commit()
    before = await _messages(db_session)
    page = await browser.page("admin", RETENTION)
    promised = _promised(page)
    assert promised == before > 0
    assert 'data-testid="retention-month"' not in page
    name = f"Chat {browser.world.project.key}/{chat.number}"
    assert re.search(rf'data-testid="retention-conversation">.*?{name}.*?>{promised}<', page, re.DOTALL)
    await conversation_retention.run_and_audit(db_session, january)
    await db_session.commit()
    assert before - await _messages(db_session) == promised


async def test_nothing_goes_today(browser: Browser, source: dict) -> None:
    page = await browser.page("admin", RETENTION)
    assert _promised(page) == 0
    assert "Nothing is due to be deleted on" in page
    assert "24 months besides the current one" in page
    assert 'data-testid="admin-partitions"' in page


async def test_a_hold_is_listed_and_its_chat_stays(
    db_session: AsyncSession, browser: Browser, source: dict, in_2029: None
) -> None:
    assert 'data-testid="retention-no-holds"' in await browser.page("admin", RETENTION)
    chat = await conversation_of(db_session, source)
    assert chat is not None
    await db_session.execute(update(Conversation).where(Conversation.id == chat.id).values(legal_hold=True))
    await db_session.commit()
    page = await browser.page("admin", RETENTION)
    assert re.search(rf'data-testid="retention-held"><li>\s*Chat {browser.world.project.key}/{chat.number}', page)
    assert "Harbour" not in page  # the title is for its members
    before = await _messages(db_session)
    assert _promised(page) == 0
    await conversation_retention.run_and_audit(db_session, LATER)
    await db_session.commit()
    assert await _messages(db_session) == before


@pytest.mark.parametrize("status", ["missing", "blocked", "unknown", "ok"])
async def test_the_state_of_the_storage_is_said(browser: Browser, monkeypatch: pytest.MonkeyPatch, status: str) -> None:
    async def told(_session: AsyncSession) -> str:
        return status

    monkeypatch.setattr(conversation_partitions, "recent_status", told)
    page = await browser.page("admin", RETENTION)
    assert ('data-testid="retention-health"' in page) is (status != "ok")


@pytest.mark.parametrize(("value", "words"), [("off", "Off for conversations"), ("all", "Covers everything")])
async def test_the_setting_of_the_search_is_shown(
    browser: Browser, monkeypatch: pytest.MonkeyPatch, value: str, words: str
) -> None:
    monkeypatch.setattr(get_settings(), "conversation_embeddings", value)
    assert words in await browser.page("admin", RETENTION)
