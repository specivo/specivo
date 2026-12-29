"""A bot whose account is locked goes on sending, and the source's page says so. ``serial``: chat partitions."""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.services import chat_pages
from specivo.testing.no_ai import AiGuard
from tests.integration.admin_pages_world import ADMIN, Browser
from tests.integration.ingest_world import message, send, sent, stored
from tests.integration.meeting_world import forget_audit_throttle
from tests.integration.request_world import build_request_world, with_staff

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]


async def test_the_page_never_says_nobody_can_send_while_a_batch_goes_in(
    client: AsyncClient, db_session: AsyncSession, no_ai_instance: AiGuard
) -> None:
    await forget_audit_throttle()
    world = await build_request_world(db_session, "CSL")
    source = await with_staff(client, db_session, world)
    page = f"{ADMIN}sources/{source['id']}/"
    account = world.user("bot")

    account.status = "locked"
    await db_session.commit()
    [row] = await sent(client, world, source, message("k1", "Berth four is free", minute=1))
    assert row["result"] == "stored"
    assert "Berth four is free" in [passage.text for passage in await stored(db_session, source)]
    assert [one.id for one in await chat_pages.connectable_sources(db_session, world.project)] == [source["id"]]
    browser = Browser(client, world)
    shown = await browser.page("admin", page)
    assert "Locked: its API keys still work." in shown
    assert "nobody can send" not in shown

    account.status = "deactivated"
    await db_session.commit()
    assert (await send(client, world, source, message("k2", "Not taken", minute=2))).status_code == 401
    assert await chat_pages.connectable_sources(db_session, world.project) == []
    assert "Deactivated: nobody can send" in await browser.page("admin", page)
