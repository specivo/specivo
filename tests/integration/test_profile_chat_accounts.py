"""The profile's "Linked chat accounts": making a code, using it, and removing the link."""

from __future__ import annotations

import re

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.testing.no_ai import AiGuard
from tests.integration.browser_session import browser_headers
from tests.integration.chat_people_world import CLIENT
from tests.integration.ingest_world import create_source
from tests.integration.meeting_world import World, call
from tests.integration.request_world import build_request_world

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

PROFILE = "/my/profile/"
CODES = "/my/chat-accounts/"


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    return await build_request_world(db_session, "PCA")


async def test_without_any_bot_the_section_is_not_there(client: AsyncClient, world: World) -> None:
    headers = await browser_headers(client, world.user("member").login)
    assert 'data-testid="chat-accounts"' not in (await client.get(PROFILE, headers=headers)).text


async def test_a_code_links_an_account_and_the_link_can_be_removed(client: AsyncClient, world: World) -> None:
    source = await create_source(client, world, name="Quartz bot")
    headers = await browser_headers(client, world.user("member").login)
    empty = (await client.get(PROFILE, headers=headers)).text
    assert "No chat account is linked yet." in empty and "Quartz bot" not in empty

    made = await client.post(CODES, headers={**headers, "HX-Request": "true"})
    assert made.status_code == 200 and "no-store" in made.headers["cache-control"] and "<html" not in made.text
    code = re.search(r"<code[^>]*>/link ([^<]+)</code>", made.text)
    assert code is not None
    whole = await client.post(CODES, headers=headers)  # without a script; the code before is void now
    assert whole.status_code == 200 and "<html" in whole.text and "no-store" in whole.headers["cache-control"]
    code = re.search(r"<code[^>]*>/link ([^<]+)</code>", whole.text)
    assert code is not None

    body = {"external_user_id": CLIENT, "link_code": code.group(1), "display_name": "<b>Dana</b>", "username": "dana"}
    used = await call(client, world, "bot", "POST", f"/api/v1/conversation-sources/{source['id']}/links/", json=body)
    assert used.status_code == 200, used.text
    linked = (await client.get(PROFILE, headers=headers)).text
    assert "&lt;b&gt;Dana&lt;/b&gt;" in linked and "<b>Dana" not in linked and "Quartz bot" in linked
    unlink = re.search(r"/my/chat-accounts/\d+/unlink/", linked)
    assert unlink is not None

    other = await browser_headers(client, world.user("author").login)
    assert "Dana" not in (await client.get(PROFILE, headers=other)).text
    assert (await client.post(unlink.group(0), headers=other)).status_code == 404
    gone = await client.post(unlink.group(0), headers=headers, follow_redirects=False)
    assert gone.status_code == 303
    after = (await client.get(gone.headers["location"], headers=headers)).text
    assert "no longer linked" in after and "Dana" not in after


async def test_a_code_needs_a_person_and_the_csrf_token(client: AsyncClient, world: World) -> None:
    headers = await browser_headers(client, world.user("member").login)
    assert (await client.post(CODES, headers={"Cookie": headers["Cookie"]})).status_code == 403
    key = {"Authorization": f"Bearer {world.keys['member']}"}
    assert (await client.post(CODES, headers=key, follow_redirects=False)).status_code in (302, 303, 401, 403)
