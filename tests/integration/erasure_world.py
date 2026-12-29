"""Erasing a person over REST and running the job in the test's session."""

from __future__ import annotations

import json
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.services import purge
from specivo.services import conversation_erasure
from tests.integration.browser_session import browser_headers
from tests.integration.meeting_world import World

ERASURES = "/api/v1/admin/conversations/erasure-requests/"


async def admin_headers(client: AsyncClient, world: World, who: str = "admin") -> dict[str, str]:
    """One browser session for each person and test: sign-ins are limited, and a rolled back job expires the rows."""
    name = f"browser {who}"
    if name not in world.keys:
        world.keys[name] = json.dumps(await browser_headers(client, world.user(who).login))
    return json.loads(world.keys[name])


async def ask(client: AsyncClient, world: World, who: str = "admin", **body: Any) -> Response:
    return await client.post(ERASURES, json=body, headers=await admin_headers(client, world, who))


async def preview(client: AsyncClient, world: World, **body: Any) -> dict:
    resp = await ask(client, world, **body)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def confirm(
    client: AsyncClient,
    world: World,
    request_id: int,
    phrase: str | None = None,
    who: str = "admin",
    fingerprint: str | None = None,
) -> Response:
    """Confirm what the preview with this *fingerprint* showed; without one, what a new preview shows."""
    headers = await admin_headers(client, world, who)
    body = {"phrase": f"ERASE {request_id}" if phrase is None else phrase, "fingerprint": fingerprint or ""}
    url = f"{ERASURES}{request_id}/confirm/"
    resp = await client.post(url, json=body, headers=headers)
    if fingerprint is not None or resp.status_code != 409:
        return resp
    error = resp.json()["errors"][0]
    if error["code"] != "preview_changed":
        return resp
    body["fingerprint"] = error["details"]["preview"]["fingerprint"]
    return await client.post(url, json=body, headers=headers)


async def report(client: AsyncClient, world: World, request_id: int) -> dict:
    headers = await admin_headers(client, world)
    resp = await client.get(f"{ERASURES}{request_id}/", headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def erase(client: AsyncClient, db: AsyncSession, world: World, **body: Any) -> dict:
    """The whole way: preview, confirmation, job; the report."""
    request_id = (await preview(client, world, **body))["id"]
    started = await confirm(client, world, request_id)
    assert started.status_code == 202, started.text
    await conversation_erasure.run(db)
    return await report(client, world, request_id)


def account(source: dict, external_user_id: str) -> dict:
    return {"source_id": source["id"], "external_user_id": external_user_id}


@contextmanager
def legacy_transcript_replacement(monkeypatch: pytest.MonkeyPatch):
    """Model an import from before replacement cleared the edit history."""
    with monkeypatch.context() as patch:
        patch.setattr(purge, "forget_replaced", AsyncMock())
        yield


async def tables_holding(db: AsyncSession, marker: str) -> list[str]:
    """Every table of the application, core's and the conversations', with *marker* anywhere in a row.

    Bytes print as hex, so the marker is looked for in that form too; compressed or encrypted bytes would hide it.
    """
    await db.flush()
    names = await db.execute(
        text(
            "SELECT n.nspname, c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace"
            " WHERE n.nspname IN ('public', 'conv') AND c.relkind IN ('r', 'p') AND NOT c.relispartition"
            " ORDER BY 1, 2"
        )
    )
    found = []
    for schema, name in names.tuples().all():
        held = await db.scalar(
            text(
                f'SELECT EXISTS (SELECT 1 FROM {schema}."{name}" t WHERE t::text ILIKE :marker OR t::text LIKE :bytes)'
            ),
            {"marker": f"%{marker}%", "bytes": f"%{marker.encode().hex()}%"},
        )
        if held:
            found.append(f"{schema}.{name}")
    return found
