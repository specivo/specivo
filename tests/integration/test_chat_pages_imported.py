"""Messages that only an imported export file says: how the pages mark them, and who learns who imported it."""

from __future__ import annotations

import re

import pytest
from httpx import AsyncClient
from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.history_import import HistoryImport
from specivo.models.member import Member
from specivo.models.role import Role
from specivo.services import chat_history_import
from specivo.services.permission_service import USERS_VISIBILITY_MEMBERS, clear_role_cache
from specivo.testing.no_ai import AiGuard
from tests.integration.chat_page_world import item, numbers, view
from tests.integration.chat_people_world import CLIENT
from tests.integration.history_world import bot_sends, connected, imported, passages, queued, run_batches, said
from tests.integration.ingest_world import message, prepare
from tests.integration.meeting_world import World, forget_audit_throttle
from tests.integration.request_world import build_request_world, client_says, staff_says

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration, pytest.mark.serial]

NOTE = "From an imported file"
MARK = 'data-mark="file"'
IN_REPLY = 'data-testid="reply-from-file"'
KNOWN_ONLY = 'data-testid="person-from-file"'
STATE = 'data-testid="history-import"'


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    await forget_audit_throttle()
    world = await build_request_world(db_session, "CPF")
    await prepare(db_session)
    return world


@pytest.fixture
async def source(client: AsyncClient, world: World) -> dict:
    return await connected(client, world)


async def _page(client: AsyncClient, world: World, source: dict, who: str = "author", query: str = "") -> str:
    page = await view(client, world, who, f"chat/{source['number']}/{query}")
    assert page.status_code == 200, page.text
    return page.text


async def test_the_mark_is_wherever_the_words_are_and_goes_when_the_bot_sends_them(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await imported(client, world, source, said(1, "The old gate code"), said(2, "Another old one"))
    answer = staff_says("3", 3, text="Which gate?", reply_to_external_id="1", thread="t1")
    await bot_sends(client, world, source, answer, client_says("4", 4, text="The gate of the yard", thread="t1"))
    by_id = {p.external_id: p.number for p in await passages(db_session, source)}
    first, third = by_id["1"], by_id["3"]

    html = await _page(client, world, source)
    assert MARK in item(html, first) and "data-from-file" in item(html, first)
    assert f"{NOTE}, imported by {world.user('author').display_name}" in item(html, first)
    assert MARK not in item(html, third), "the bot sent it"
    assert IN_REPLY in item(html, third) and NOTE in item(html, third), "it quotes one that is only in the file"
    thread = re.search(r"\?thread=\d+", html)
    assert thread is not None
    assert IN_REPLY in await _page(client, world, source, query=thread.group(0))
    found = await _page(client, world, source, query="?q=gate+code")
    assert numbers(found) == [first] and MARK in found

    await bot_sends(client, world, source, client_says("1", 1, text="The old gate code"))
    html = await _page(client, world, source)
    assert MARK not in item(html, first) and "data-from-file" not in item(html, first)
    assert IN_REPLY not in html
    assert MARK in item(html, by_id["2"]), "nobody has confirmed the other one"


async def test_the_history_says_which_message_only_a_file_has(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await imported(client, world, source, said(1, "From the file"))
    await bot_sends(client, world, source, message("2", "From the bot", minute=2))
    await bot_sends(client, world, source, message("2", "From the bot, edited", minute=2, version=1))
    base = f"/api/v1/projects/{world.project.key}/conversations/chat/{source['number']}/passages"
    by_id = {p.external_id: p.number for p in await passages(db_session, source)}
    headers = {"Authorization": f"Bearer {world.keys['author']}"}
    gone = await client.delete(f"{base}/{by_id['1']}/", headers=headers)
    assert gone.status_code in (200, 204), gone.text
    html = await _page(client, world, source, query="?tab=history")
    rows = re.findall(r'data-testid="history-row".*?</li>', html, re.S)
    marked = ["history-from-file" in row for row in rows if f"#{by_id['1']}<" in row]
    others = ["history-from-file" in row for row in rows if f"#{by_id['2']}<" in row]
    assert marked and all(marked), "whose words they were stays said"
    assert others and not any(others)


async def test_who_imported_it_is_named_only_to_those_who_may_see_them(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict
) -> None:
    await imported(client, world, source, said(1, "From the file"), who="author")
    importer = world.user("author")
    assert f"imported by {importer.display_name}" in await _page(client, world, source, "member")
    # The importer has left the project, and a viewer lists only the members of their projects.
    viewers = update(Role).where(Role.name == "CPF Viewer").values(users_visibility=USERS_VISIBILITY_MEMBERS)
    await db_session.execute(viewers)
    await db_session.execute(delete(Member).where(Member.user_id == importer.id))
    await db_session.commit()
    clear_role_cache(db_session)
    for query in ("", "?q=file", "?tab=history", "?tab=people"):
        html = await _page(client, world, source, "member", query)
        assert importer.display_name not in html and importer.login not in html, query
        assert "imported by" not in html, query
    html = await _page(client, world, source, "member")
    assert MARK in item(html, numbers(html)[0]) and NOTE in html, "that it comes from a file stays said"


async def test_an_account_known_only_from_a_file_reads_so(client: AsyncClient, world: World, source: dict) -> None:
    await imported(client, world, source, said(1, by=int(CLIENT)), said(2, by=777))
    assert (await _page(client, world, source, query="?tab=people")).count(KNOWN_ONLY) == 2
    await bot_sends(client, world, source, client_says("3", 3))
    html = await _page(client, world, source, query="?tab=people")
    rows = re.findall(r'data-testid="person-row".*?\n</li>', html, re.S)
    assert {("Sam Lee" in row, KNOWN_ONLY in row) for row in rows} == {(True, True), (False, False)}


async def test_the_settings_show_how_far_an_import_is(
    client: AsyncClient, world: World, db_session: AsyncSession, source: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert STATE not in await _page(client, world, source, query="?tab=settings")
    monkeypatch.setattr(chat_history_import._imports, "DIRECT_MESSAGES", 0)
    monkeypatch.setattr(chat_history_import._imports, "BATCH", 2)
    import_id = await queued(client, world, source, *(said(n) for n in range(1, 6)))
    assert "0 of 5 entries" in await _page(client, world, source, query="?tab=settings")
    await run_batches(db_session, 1)
    html = await _page(client, world, source, query="?tab=settings")
    assert 'data-state="running"' in html and "2 of 5 entries" in html
    for query in ("?tab=settings", ""):  # a reader has no settings
        assert STATE not in await _page(client, world, source, "member", query)

    failed = {"state": "failed", "error": "conversation_paused", "finished_at": HistoryImport.created_at}
    await db_session.execute(update(HistoryImport).where(HistoryImport.id == import_id).values(**failed))
    await db_session.commit()
    html = await _page(client, world, source, query="?tab=settings")
    assert 'data-state="failed"' in html and "The chat was paused." in html
    assert "conversation_paused" not in html, "a sentence, not the code"
    await db_session.execute(update(HistoryImport).values(state="done", error=None))
    await db_session.commit()
    assert STATE not in await _page(client, world, source, query="?tab=settings")
