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


#: Agents whose person cannot see ``seed`` (``priya`` cannot reach ``home``, ``omar`` sees his own issues only).
#: Reads bind an agent to its person, so ``seed`` is hidden from them like a missing issue.
UNSEEN = frozenset({"for_priya", "for_omar"})


def hidden(resp: Response, *texts: str) -> None:
    """*resp* answers like a missing item (404 ``not_found``), and names none of *texts*."""
    assert resp.status_code == 404, resp.text
    assert resp.json()["errors"][0]["code"] == "not_found", resp.text
    for text in texts:
        # A missing issue's 404 quotes the key that was asked for; nothing else may name it.
        assert text not in resp.text.replace(f"'{text}'", ""), resp.text


def stopped(resp: Response, who: str, *texts: str) -> bool:
    """:func:`hidden` for an agent in :data:`UNSEEN`, else :func:`refused`; True when refused (audited)."""
    if who in UNSEEN:
        hidden(resp, *texts)
        return False
    refused(resp, *texts)
    return True


def denied_by_own_rules(resp: Response) -> None:
    """*resp* is a refusal of the caller's own rights (a person signed in), not the guard's."""
    assert resp.status_code in (403, 404), resp.text
    assert resp.json()["errors"][0]["code"] != REFUSED, resp.text
