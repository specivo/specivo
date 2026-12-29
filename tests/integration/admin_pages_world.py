"""Pages as a person at a browser asks for them: signed in, forms with a CSRF token, no redirect followed."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from typing import Any

from httpx import AsyncClient, Response

from tests.integration.browser_session import browser_headers
from tests.integration.meeting_world import World

ADMIN = "/admin/conversations/"


@dataclass
class Browser:
    """The people of a world, each signed in once (sign-ins are limited)."""

    client: AsyncClient
    world: World
    sessions: dict[str, dict[str, str]] = field(default_factory=dict)

    async def headers(self, who: str) -> dict[str, str]:
        if who not in self.sessions:
            self.sessions[who] = await browser_headers(self.client, self.world.user(who).login)
        return self.sessions[who]

    async def get(self, who: str, url: str) -> Response:
        return await self.client.get(url, headers=await self.headers(who), follow_redirects=False)

    async def page(self, who: str, url: str) -> str:
        """The words and tags of the page, unescaped; it has to open."""
        resp = await self.get(who, url)
        assert resp.status_code == 200, f"{url}: {resp.status_code} {resp.text[:500]}"
        assert resp.headers["cache-control"] == "private, no-store", url
        return html.unescape(resp.text)

    async def post(self, who: str, url: str, **data: Any) -> Response:
        headers = await self.headers(who)
        return await self.client.post(url, data=data, headers=headers, follow_redirects=False)

    async def saved(self, who: str, url: str, **data: Any) -> str:
        """Where a form that was taken leads."""
        resp = await self.post(who, url, **data)
        assert resp.status_code == 303, f"{url}: {resp.status_code} {resp.text[:3000]}"
        return resp.headers["location"]

    async def saved_get(self, who: str, url: str) -> str:
        """Where a form that only asks for a page leads."""
        resp = await self.get(who, url)
        assert resp.status_code == 303, f"{url}: {resp.status_code}"
        return resp.headers["location"]


def value_of(page: str, name: str) -> str:
    """The value of the first field called *name*."""
    found = re.search(rf'name="{name}" value="([^"]*)"', page)
    assert found, name
    return found[1]


def frame_is_whole(page: str) -> bool:
    """Whether the bell and the sidebar's link to the clients are there: what an answer to a POST can lose."""
    return 'data-testid="sidebar-clients"' in page and 'class="sp-notif-bell"' in page
