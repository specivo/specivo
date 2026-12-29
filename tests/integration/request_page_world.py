"""The pages of client requests as a browser asks for them, on top of the request world."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from httpx import AsyncClient, Response

from specivo.core.config import get_settings
from specivo.services.auth_service import _make_access_token
from tests.integration.ingest_world import START
from tests.integration.meeting_world import World

TABS = ("open", "overdue", "unlinked", "resolved")


async def get(client: AsyncClient, world: World, who: str, path: str, **kwargs: Any) -> Response:
    """*path* as *who* sees it, signed in with a session cookie."""
    cookies = {"access_token": _make_access_token(world.user(who), get_settings())}
    return await client.get(path, cookies=cookies, follow_redirects=False, **kwargs)


def inbox_url(world: World, tail: str = "") -> str:
    return f"/projects/{world.project.key}/conversation-requests/{tail}"


async def inbox(client: AsyncClient, world: World, who: str, tail: str = "") -> str:
    page = await get(client, world, who, inbox_url(world, tail))
    assert page.status_code == 200, page.text[:300]
    assert page.headers["cache-control"] == "private, no-store"
    return page.text


def counts(html: str) -> dict[str, int]:
    """The number on each tab that is shown."""
    return {name: int(n) for name, n in re.findall(r'data-sp-inbox-count="(\w+)">(\d+)<', html)}


def rows(html: str) -> list[int]:
    """The ids of the requests in the list, in its order."""
    return [int(i) for i in re.findall(r'id="sp-request-(\d+)"', html)]


def row(html: str, request_id: int) -> str:
    found = re.search(rf'<li class="sp-request[^"]*" id="sp-request-{request_id}".*?\n    </li>', html, re.S)
    assert found is not None, f"request {request_id} is not on the page"
    return found.group(0)


def actions(html: str) -> list[str]:
    return re.findall(r'data-sp-request-do="(\w+)"', html)


def minutes_ago(minutes: int) -> int:
    """The ``minute`` of a message sent that long ago."""
    return int((datetime.now(UTC) - START).total_seconds() // 60) - minutes
