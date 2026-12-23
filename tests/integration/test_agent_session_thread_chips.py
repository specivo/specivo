"""The thread filter chips of a long session's steps: the first row, "Show more", and what the URL keeps.

One client session with 40 subagents, each with one step (41 steps: three pages of 20).
"""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
import pytest_asyncio
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.models.agent_work_session import AgentWorkSession
from specivo.services.auth_service import _make_access_token
from specivo.services.permission_service import clear_role_cache
from tests.integration.long_agent_session import seed_long_session

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

SUBAGENTS = 40


@pytest_asyncio.fixture
async def long_session(db_session: AsyncSession) -> dict[str, Any]:
    clear_role_cache(db_session)
    found = await seed_long_session(db_session, "ATC", SUBAGENTS)
    clear_role_cache(db_session)
    return found


async def _get(
    client: AsyncClient, url: str, found: dict[str, Any], headers: dict[str, str] | None = None, **params: str
):
    token = _make_access_token(found["world"].manager, get_settings())
    resp = await client.get(url, params=params, cookies={"access_token": token}, headers=headers or {})
    assert resp.status_code == 200, resp.text
    return resp


def _page(found: dict[str, Any]) -> str:
    return f"/projects/{found['key']}/agent-sessions/{found['main']}/"


def _nav(html: str) -> str:
    return html.split('data-testid="as-thread-filter"')[1].split("</nav>")[0]


def _chips(html: str) -> int:
    return html.count('data-testid="as-thread-option"')


async def test_the_first_row_has_twenty_chips_and_show_more(client: AsyncClient, long_session: dict) -> None:
    html = (await _get(client, _page(long_session), long_session)).text
    assert _chips(html) == 20
    assert f"Show 20 of {SUBAGENTS - 17} more subagents" in html
    assert " autofocus" not in _nav(html)


async def test_show_more_pushes_threads_keeps_the_page_and_focuses_one_new_chip(
    client: AsyncClient, long_session: dict
) -> None:
    page = _page(long_session)
    headers = {"HX-Request": "true", "HX-Current-URL": f"http://test{page}?page=2&issues_page=1"}
    resp = await _get(client, f"{page}timeline/", long_session, headers, threads="37", more="1", page="2")
    html = resp.text
    assert _chips(html) == 3 + 37
    assert _nav(html).count(" autofocus") == 1
    pushed = parse_qs(urlsplit(resp.headers["HX-Push-Url"]).query)
    assert pushed["threads"] == ["37"] and pushed["page"] == ["2"] and "more" not in pushed
    # The last three subagents still wait for the next "Show more", which keeps the page too.
    more = html.split('data-testid="as-thread-more"')[0].rsplit("<a ", 1)[1]
    assert "threads=57" in more and "page=2" in more
    # The pager keeps the longer row.
    pager = html.split('data-testid="as-timeline-pager"')[1]
    assert "threads=37" in pager


async def test_a_reloaded_page_with_more_moves_no_focus(client: AsyncClient, long_session: dict) -> None:
    html = (await _get(client, _page(long_session), long_session, threads="37", more="1")).text
    assert _chips(html) == 40
    assert " autofocus" not in _nav(html)


async def test_a_subagent_page_has_no_thread_row(
    client: AsyncClient, db_session: AsyncSession, long_session: dict
) -> None:
    child = (
        (
            await db_session.execute(
                select(AgentWorkSession.id).where(
                    AgentWorkSession.user_id == long_session["world"].agent.id, AgentWorkSession.thread.is_not(None)
                )
            )
        )
        .scalars()
        .first()
    )
    html = (await _get(client, f"/projects/{long_session['key']}/agent-sessions/{child}/", long_session)).text
    assert 'data-testid="as-thread-filter"' not in html and 'data-testid="as-thread-more"' not in html
