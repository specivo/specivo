"""Undoing a redaction over REST and on the History tab: who may, and that every reader sees the words again.

Readers of ``meeting_world`` as in ``test_meeting_redaction_purge_api``: only
``admin`` (a global administrator) signed in in a browser may undo; the
project administrator (``manager``), the reviewer (``author``), every API key,
an agent and a login token are refused. There is no MCP tool for it.
"""

from __future__ import annotations

import json

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.conversations.models.excerpt import ExcerptPart
from specivo.mcp.server import mcp
from specivo.models.security_audit import SecurityAuditLog
from specivo.testing.browser_client import replayed_token_headers
from specivo.testing.conftest_base import only_own_audit_rows
from tests.integration.browser_session import login_token
from tests.integration.meeting_world import World, add_issue, build_world, call
from tests.integration.test_meeting_redaction_purge_api import (
    MISHEARD,
    SECRET,
    _code,
    _cookies,
    _leaks,
    _redacted_meeting,
    _session,
)

pytestmark = [pytest.mark.asyncio(loop_scope="function"), pytest.mark.integration]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    built = await build_world(db_session, "MUN")
    await add_issue(db_session, built, "linked")
    await db_session.commit()
    return built


def _undo_path(world: World, number: int, redaction_id: str) -> str:
    return f"{world.base}{number}/redactions/{redaction_id}/undo/"


async def test_an_administrator_undoes_and_every_reader_sees_the_words_again(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    number, redaction_id = await _redacted_meeting(client, world)
    participant = await _session(client, world, "participant")
    before = await client.get(f"{world.base}{number}/revisions/", headers=participant)
    assert not _leaks(before.text)

    resp = await client.post(
        _undo_path(world, number, redaction_id), json={"confirm": True}, headers=await _session(client, world, "admin")
    )

    assert resp.status_code == 200, resp.text
    assert resp.headers["cache-control"] == "private, no-store"
    out = resp.json()
    assert (out["span_placed"], out["unplaced"], out["restored_revisions"], out["kept_revisions"]) == (
        True,
        None,
        1,
        0,
    )
    assert not _leaks(resp.text)
    # A participant, signed in or through a key, reads the passage and its history again.
    for headers in (participant, {"Authorization": f"Bearer {world.keys['participant']}"}):
        passages = await client.get(f"{world.base}{number}/passages/", headers=headers)
        assert SECRET in passages.text
        history = await client.get(f"{world.base}{number}/revisions/", headers=headers)
        assert SECRET in history.text and MISHEARD in history.text
        assert [r["action"] for r in history.json()["items"]][-2:] == ["redact", "unredact"]
    assert (await client.get(f"{world.base}{number}/redactions/", headers=participant)).json()["items"] == []
    rows = (
        await db_session.execute(
            only_own_audit_rows(
                select(SecurityAuditLog).where(
                    SecurityAuditLog.project_id == world.project.id,
                    SecurityAuditLog.event_type == "meeting_transcript_redaction_undone",
                )
            )
        )
    ).scalars()
    events = list(rows)
    assert len(events) == 1 and events[0].user_id == world.user("admin").id
    assert events[0].details["redaction_id"] == redaction_id
    assert not _leaks(json.dumps(events[0].details)) and "vault" not in json.dumps(events[0].details)
    # A second undo finds no redaction.
    again = await client.post(
        _undo_path(world, number, redaction_id), json={"confirm": True}, headers=await _session(client, world, "admin")
    )
    assert again.status_code == 404


async def test_undo_is_refused_to_keys_tokens_agents_non_instance_admins_and_without_confirm(
    client: AsyncClient, world: World
) -> None:
    number, redaction_id = await _redacted_meeting(client, world)
    path = _undo_path(world, number, redaction_id)
    for who in ("author", "manager", "admin"):
        resp = await call(client, world, who, "POST", path, json={"confirm": True})
        assert resp.status_code == 403 and _code(resp) == "api_key_not_allowed", who
    resp = await call(client, world, "agent", "POST", path, json={"confirm": True})
    assert resp.status_code == 403
    for who in ("manager", "admin"):
        # One sign-in per person (the login rate limit): the token as a Bearer header, then replayed as the cookie.
        token = await login_token(client, world.user(who).login)
        for headers in ({"Authorization": f"Bearer {token}"}, await replayed_token_headers(client, token)):
            resp = await client.post(path, json={"confirm": True}, headers=headers)
            assert resp.status_code == 403 and _code(resp) == "api_key_not_allowed", who
    # A project administrator may see and purge the text, but not undo the redaction.
    for who in ("author", "manager"):
        resp = await client.post(path, json={"confirm": True}, headers=await _session(client, world, who))
        assert resp.status_code == 403 and _code(resp) == "permission_denied", who
    resp = await client.post(path, json={"confirm": True}, headers=await _session(client, world, "participant"))
    assert resp.status_code == 403
    resp = await client.post(path, json={"confirm": True}, headers=await _session(client, world, "outsider"))
    assert resp.status_code == 404
    admin = await _session(client, world, "admin")
    for body in ({}, {"confirm": "true"}, {"confirm": 1}):
        resp = await client.post(path, json=body, headers=admin)
        assert resp.status_code == 422, body
    # Nothing changed: the redaction is still there and the participant still gets the placeholder.
    listed = await client.get(f"{world.base}{number}/redactions/", headers=admin)
    assert [r["id"] for r in listed.json()["items"]] == [redaction_id]
    history = await client.get(f"{world.base}{number}/revisions/", headers=await _session(client, world, "participant"))
    assert not _leaks(history.text)


async def test_a_purged_redaction_answers_409(client: AsyncClient, world: World) -> None:
    number, redaction_id = await _redacted_meeting(client, world)
    admin = await _session(client, world, "admin")
    purge = f"{world.base}{number}/redactions/{redaction_id}/purge/"
    assert (await client.post(purge, json={"confirm": True}, headers=admin)).status_code == 200
    resp = await client.post(_undo_path(world, number, redaction_id), json={"confirm": True}, headers=admin)
    assert resp.status_code == 409 and _code(resp) == "redaction_purged"
    listed = await client.get(f"{world.base}{number}/redactions/", headers=admin)
    assert listed.json()["items"][0]["purged_at"] is not None


async def test_the_history_tab_offers_the_undo_to_instance_administrators_only(
    client: AsyncClient, world: World
) -> None:
    number, redaction_id = await _redacted_meeting(client, world)
    url = f"/projects/{world.project.key}/meetings/{number}/"
    for who in ("participant", "author", "manager"):
        html = (await client.get(url, params={"tab": "history"}, cookies=_cookies(world.user(who)))).text
        assert 'data-testid="history-undo"' not in html and 'data-testid="undo-dialog"' not in html, who
    html = (await client.get(url, params={"tab": "history"}, cookies=_cookies(world.user("admin")))).text
    assert 'data-testid="history-undo"' in html and 'data-testid="undo-dialog"' in html
    assert f'data-sp-redaction="{redaction_id}"' in html
    resp = await client.post(
        _undo_path(world, number, redaction_id), json={"confirm": True}, headers=await _session(client, world, "admin")
    )
    assert resp.status_code == 200, resp.text
    after = await client.get(url, params={"tab": "history", "notice": "undone"}, cookies=_cookies(world.user("admin")))
    html = after.text
    assert 'data-testid="history-undone"' in html and 'data-testid="meeting-undone"' in html
    assert 'data-testid="history-undo"' not in html and 'data-testid="history-purge"' not in html
    assert "Undid a redaction" in html


async def test_no_mcp_tool_undoes_a_redaction() -> None:
    names = {tool.name for tool in mcp._tool_manager.list_tools()}
    assert not [name for name in names if "unredact" in name or "undo" in name], names


async def test_hiding_the_placeholder_again_moves_nothing_and_still_covers_the_words(
    client: AsyncClient, world: World, db_session: AsyncSession
) -> None:
    """The second redaction hides an edit of the history; its span is the first one's placeholder."""
    number, first = await _redacted_meeting(client, world)
    base = f"{world.base}{number}"

    async def passage() -> dict:
        listed = await call(client, world, "author", "GET", f"{base}/passages/")
        return {p["number"]: p for p in listed.json()["items"]}[2]

    two = await passage()
    body = {"lock_version": two["lock_version"], "text": two["text"].replace("Keep it safe", "Keep it well")}
    edited = await call(client, world, "author", "PATCH", f"{base}/passages/2/", json=body)
    assert edited.status_code == 200, edited.text
    two = await passage()
    quoted = two["text"].index("Keep it well")
    part = {"from": 2, "start_offset": quoted, "end_offset": quoted + len("Keep it well")}
    made = await call(client, world, "author", "POST", f"{base}/excerpts/", json={"parts": [part]})
    assert made.status_code == 201, made.text
    spans = select(ExcerptPart.span_start, ExcerptPart.span_end).where(ExcerptPart.span_start.is_not(None))
    before = [tuple(row) for row in await db_session.execute(spans)]
    assert (quoted, quoted + len("Keep it well")) in before

    start = two["text"].index("[redacted]")
    span = {"start": start, "end": start + len("[redacted]"), "lock_version": two["lock_version"]}
    again = await client.post(f"{base}/passages/2/redact/", json=span, headers=await _session(client, world, "author"))
    assert again.status_code == 200, again.text
    assert (await passage())["text"] == two["text"]
    assert [tuple(row) for row in await db_session.execute(spans)] == before

    undone = await client.post(
        _undo_path(world, number, first), json={"confirm": True}, headers=await _session(client, world, "admin")
    )
    assert undone.status_code == 200, undone.text
    assert not _leaks((await passage())["text"])  # the second redaction still stands
