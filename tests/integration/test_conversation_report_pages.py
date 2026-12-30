"""The report pages about conversations with clients, and the project's settings for requests."""

from __future__ import annotations

import html as html_lib
import json
import re
from datetime import UTC, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.models.client import Client
from specivo.models.project import EnabledModule
from specivo.testing.no_ai import AiGuard
from tests.integration.chat_page_world import items
from tests.integration.chat_world import add_message, chat_row, create_chat
from tests.integration.client_world import build_client_world, make_client
from tests.integration.meeting_world import World, add_issue
from tests.integration.request_page_world import get
from tests.integration.request_world import configure

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def world(db_session: AsyncSession, no_ai_instance: AiGuard) -> World:
    return await build_client_world(db_session, "CRP")


def _report(world: World, name: str, query: str = "") -> str:
    return f"/projects/{world.project.key}/reports/{name}/{query}"


async def test_a_bad_period_comes_back_in_the_form(client: AsyncClient, world: World) -> None:
    for query, field, typed in (
        ("?from=2026-12-20&to=2026-12-01", "", "2026-12-20"),
        ("?from=2020-01-01&to=2026-12-01", "", "2020-01-01"),
        ("?from=soon", "from", "soon"),
        ("?to=1066-10-14", "to", "1066-10-14"),
    ):
        page = await get(client, world, "author", _report(world, "conversation-requests", query))
        assert page.status_code == 422 and 'data-testid="report-error"' in page.text, query
        assert f'value="{typed}"' in page.text and 'aria-invalid="true"' in page.text, query
        assert 'data-testid="sidebar-project-conversations"' in page.text
        if field:
            [box] = [line for line in page.text.splitlines() if 'aria-invalid="true"' in line]
            assert f'name="{field}"' in box, query


async def test_an_empty_report_says_so(client: AsyncClient, world: World) -> None:
    page = await get(client, world, "author", _report(world, "conversation-requests"))
    assert page.status_code == 200 and 'data-testid="report-empty"' in page.text and "report-chart" not in page.text


@pytest.mark.serial
async def test_the_activity_of_a_project_without_active_clients_says_so(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    """The same words without a client and when the only one is archived; one where nothing happened is listed."""
    empty = 'data-testid="activity-empty">This project has no active clients.</p>'

    async def activity() -> str:
        page = await get(client, world, "author", _report(world, "client-activity"))
        assert page.status_code == 200
        return page.text

    assert empty in await activity()
    made = await make_client(client, world, "Zephyr Freight")
    page = await activity()
    assert "Zephyr Freight" in page and "activity-empty" not in page
    (await db_session.get_one(Client, made["id"])).archived_at = datetime.now(UTC)
    await db_session.commit()
    page = await activity()
    assert empty in page and "Zephyr" not in page


async def test_the_window_of_the_activity_is_picked(client: AsyncClient, world: World) -> None:
    for query, days in (("", 14), ("?days=90", 90), ("?days=45", 45), ("?days=0", 14), ("?days=x", 14)):
        page = (await get(client, world, "author", _report(world, "client-activity", query))).text
        assert f'<option value="{days}" selected>' in page, query


@pytest.mark.serial
async def test_the_activity_says_in_words_that_nobody_wrote(
    client: AsyncClient, db_session: AsyncSession, world: World
) -> None:
    made = await make_client(
        client, world, "Zephyr <Freight>", projects=[{"key": world.project.key, "dedicated": True}]
    )
    await add_issue(db_session, world, "Crane")
    page = (await get(client, world, "author", _report(world, "client-activity"))).text
    assert "Zephyr &lt;Freight&gt;" in page and 'data-testid="activity-no-chat"' in page
    row = await chat_row(db_session, world, (await create_chat(client, world))["number"])
    row.client_id = made["id"]
    await db_session.commit()
    page = (await get(client, world, "author", _report(world, "client-activity"))).text
    assert items(page, "activity-silent") == ["Its issues changed, but nobody wrote in its chats"]
    # A manager who may not open that chat reads what stands there for a client without any.
    outside = (await get(client, world, "manager", _report(world, "client-activity"))).text
    assert items(outside, "activity-no-chat") == ["No chat you can open"]
    assert "Zephyr &lt;Freight&gt;" in outside and "activity-silent" not in outside
    await add_message(db_session, row, "Hello again", at=datetime.now(UTC))
    await db_session.commit()
    assert "activity-silent" not in (await get(client, world, "author", _report(world, "client-activity"))).text


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def _settings(page: str) -> dict:
    found = re.search(r'data-testid="request-settings"[^>]*?data-values=\'([^\']*)\'', page, re.S)
    assert found is not None
    return json.loads(html_lib.unescape(found.group(1)))


async def test_the_settings_show_what_is_in_effect(client: AsyncClient, db_session: AsyncSession, world: World) -> None:
    url = f"/projects/{world.project.key}/settings/"
    values = _settings((await get(client, world, "manager", url)).text)
    assert values["conversation_request_rule"] == "every_client_message" and values["request_gap_hours"] == 4
    hours = {
        "timezone": "Asia/Bangkok",
        "weekdays": [1, 6],
        "start": "20:00",
        "end": "24:00",
        "holidays": ["2027-01-01"],
    }
    await configure(client, world, request_requires_issue=True, working_hours=hours)
    values = _settings((await get(client, world, "manager", url)).text)
    # A time field has no 24:00.
    assert values["request_requires_issue"] is True and values["working_hours"] == {**hours, "end": "00:00"}
    assert (await get(client, world, "author", url)).status_code == 403

    await db_session.execute(
        delete(EnabledModule).where(EnabledModule.project_id == world.project.id, EnabledModule.name == "conversations")
    )
    await db_session.commit()
    page = (await get(client, world, "manager", url)).text
    assert "request-settings" not in page and "settings-tab-requests" not in page
