"""A numeric status filter beyond an ``int4`` id is a 422 on every list that takes one, never a 500.

The shared ``resolve_status_filter`` bounds the id before it reaches the
database (asyncpg would overflow on a bigger number). Each caller is checked:
the issue list over REST, the web issue list (list and board views), its
table partial, the board fragment, MCP ``list_issues`` and the timeline.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.config import get_settings
from specivo.core.constants import MAX_DB_INT
from specivo.core.exceptions import ValidationError
from specivo.mcp.tools import _list_issues
from specivo.models.user import User
from specivo.services.auth_service import _make_access_token
from specivo.services.issue_statuses import resolve_status_filter
from tests.integration.timeline_world import TimelineWorld, build_timeline_world, dated, dec

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]

TOO_BIG = str(MAX_DB_INT + 1)
HUGE = "99999999999"


@pytest.fixture
async def tw(db_session: AsyncSession) -> TimelineWorld:
    world = await build_timeline_world(db_session, "SFB")
    await dated(db_session, world, "Plan the launch", dec(2), dec(6))
    return world


def bearer(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {_make_access_token(user, get_settings())}"}


def cookie(user: User) -> dict[str, str]:
    return {"access_token": _make_access_token(user, get_settings())}


# ---------------------------------------------------------------------------
# The shared helper
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", [TOO_BIG, HUGE, "1" * 400, MAX_DB_INT + 1, -1])
async def test_an_id_beyond_int4_is_refused(db_session: AsyncSession, value: str | int) -> None:
    with pytest.raises(ValidationError) as refused:
        await resolve_status_filter(db_session, value)
    assert refused.value.field == "status"


@pytest.mark.parametrize(("value", "expected"), [(str(MAX_DB_INT), MAX_DB_INT), (" 12 ", 12), (7, 7)])
async def test_an_id_within_int4_is_taken_as_is(db_session: AsyncSession, value: str | int, expected: int) -> None:
    assert await resolve_status_filter(db_session, value) == expected


@pytest.mark.parametrize("value", ["-1", "\u0661\u0662", "1e3", "\x00x", "In\tProgress"])
async def test_anything_but_ascii_digits_is_read_as_a_name(db_session: AsyncSession, value: str) -> None:
    with pytest.raises(ValidationError) as refused:
        await resolve_status_filter(db_session, value)
    assert "Unknown status filter" in refused.value.message


# ---------------------------------------------------------------------------
# Each caller
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", [TOO_BIG, HUGE])
async def test_rest_issue_list(client: AsyncClient, tw: TimelineWorld, value: str) -> None:
    resp = await client.get(
        f"/api/v1/projects/{tw.home.key}/issues/", params={"status": value}, headers=bearer(tw.alex)
    )
    assert resp.status_code == 422, resp.text
    (err,) = resp.json()["errors"]
    assert err["field"] == "status"


async def test_rest_issue_list_refuses_a_nul_byte(client: AsyncClient, tw: TimelineWorld) -> None:
    resp = await client.get(
        f"/api/v1/projects/{tw.home.key}/issues/", params={"status": "\x00x"}, headers=bearer(tw.alex)
    )
    assert resp.status_code == 422, resp.text


async def test_rest_issue_list_still_takes_a_real_id(
    client: AsyncClient, db_session: AsyncSession, tw: TimelineWorld
) -> None:
    """Positive control: the same read with an id that exists lists the issue."""
    issue = await dated(db_session, tw, "Write the changelog", None, dec(9))
    resp = await client.get(
        f"/api/v1/projects/{tw.home.key}/issues/", params={"status": str(issue.status_id)}, headers=bearer(tw.alex)
    )
    assert resp.status_code == 200, resp.text
    assert "Write the changelog" in [item["subject"] for item in resp.json()["items"]]


@pytest.mark.parametrize("view", ["list", "board"])
async def test_web_issue_list(client: AsyncClient, tw: TimelineWorld, view: str) -> None:
    resp = await client.get(
        f"/projects/{tw.home.key}/issues/", params={"status": HUGE, "view": view}, cookies=cookie(tw.alex)
    )
    assert resp.status_code == 422, resp.text


async def test_web_issue_table_partial(client: AsyncClient, tw: TimelineWorld) -> None:
    resp = await client.get(
        "/partials/issues/table/", params={"project_key": tw.home.key, "status": HUGE}, cookies=cookie(tw.alex)
    )
    assert resp.status_code == 422, resp.text


async def test_web_board_fragment(client: AsyncClient, tw: TimelineWorld) -> None:
    resp = await client.get(
        f"/partials/projects/{tw.home.key}/issues/board/", params={"status": HUGE}, cookies=cookie(tw.alex)
    )
    assert resp.status_code == 422, resp.text


async def test_mcp_list_issues(db_session: AsyncSession, tw: TimelineWorld) -> None:
    with pytest.raises(ValidationError) as refused:
        await _list_issues(db_session, tw.alex, project_key=tw.home.key, status=HUGE)
    assert refused.value.field == "status"


async def test_timeline(client: AsyncClient, tw: TimelineWorld) -> None:
    resp = await client.get(
        f"/api/v1/projects/{tw.home.key}/timeline/", params={"status": TOO_BIG}, headers=bearer(tw.alex)
    )
    assert resp.status_code == 422, resp.text
    (err,) = resp.json()["errors"]
    assert err["field"] == "status"
