"""REST helpers of the "on behalf of" tests built on ``on_behalf_writes_world``.

A call goes out as an agent (its API key) or as a person (a login token),
so one test can compare an agent with the person it works for.
"""

from __future__ import annotations

from typing import Any

from httpx import AsyncClient, Response

from specivo.core.config import get_settings
from specivo.services.auth_service import _make_access_token
from tests.integration.on_behalf_writes_world import REFUSED, World


def headers(w: World, who: str) -> dict[str, str]:
    """The ``Authorization`` header of *who*: an agent's key, or a person's login token."""
    token = w.keys[who] if who in w.keys else _make_access_token(w.user(who), get_settings())
    return {"Authorization": f"Bearer {token}"}


async def send(client: AsyncClient, w: World, who: str, method: str, url: str, **kwargs: Any) -> Response:
    """*method* on ``/api/v1{url}`` as *who*; *kwargs* go to httpx (``json``, ``data``, ``files``)."""
    return await client.request(method, f"/api/v1{url}", headers=headers(w, who), **kwargs)


def refused(resp: Response, *hidden: str) -> None:
    """*resp* is the guard's 403, and names none of *hidden*."""
    assert resp.status_code == 403, resp.text
    assert resp.json()["errors"][0]["code"] == REFUSED, resp.text
    for text in hidden:
        assert text not in resp.text


def denied_by_own_rules(resp: Response) -> None:
    """*resp* is a refusal of the caller's own rights (a person signed in), not the guard's."""
    assert resp.status_code in (403, 404), resp.text
    assert resp.json()["errors"][0]["code"] != REFUSED, resp.text
