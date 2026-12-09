"""``specivo_link`` over MCP: add, repeat, remove, confirm, and the "on behalf of" guard.

World: ``on_behalf_writes_world``. Every call goes through the registered tool, authenticated by an API key as a
real client is, so the key's project limit and the acting principal are bound.
All users are non-admin. ``alex`` writes in ``home``; ``dana`` only reads
there; ``for_dana`` is a service account with write rights working for Dana,
so it is refused what Dana could not do. Each result is read back from the
graph, from the other end. No embedding model is configured.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.mcp.auth import mcp_raw_key_var
from specivo.mcp.register.links import specivo_get_links, specivo_link
from specivo.models.entity_link import KIND_TYPED_LINK, EntityLink
from specivo.services.api_key_service import ApiKeyService
from tests.integration.mcp_meeting_world import audit_rows, use_test_session  # noqa: F401
from tests.integration.on_behalf_writes_world import REFUSED, World, build_world, refusals

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    w = await build_world(db_session, "TLM")
    _key, raw = await ApiKeyService().create_key(db_session, w.user("alex").id, "tlm-alex")
    w.keys["alex"] = raw
    _key, raw = await ApiKeyService().create_key(
        db_session, w.user("alex").id, "tlm-alex-away", scopes={"projects": [w.away.key]}
    )
    w.keys["alex_away_only"] = raw
    await db_session.commit()
    return w


async def _call(w: World, who: str, **kwargs: Any) -> str:
    token = mcp_raw_key_var.set(w.keys[who])
    try:
        return await specivo_link(**kwargs)
    finally:
        mcp_raw_key_var.reset(token)


async def _refused(db: AsyncSession, w: World, who: str, **kwargs: Any) -> str:
    with pytest.raises(ToolError) as exc:
        await _call(w, who, **kwargs)
    for row in (w.tracker, w.status, w.priority, *w.projects.values(), *w.users.values()):
        await db.refresh(row)
    return str(exc.value)


async def _typed_edges(w: World, who: str, ref: str) -> list[dict]:
    token = mcp_raw_key_var.set(w.keys[who])
    try:
        data = json.loads(await specivo_get_links(ref=ref, types=["typed_link"]))
    finally:
        mcp_raw_key_var.reset(token)
    return data["edges"]


async def _typed_count(db: AsyncSession) -> int:
    return int(await db.scalar(select(func.count(EntityLink.id)).where(EntityLink.kind == KIND_TYPED_LINK)) or 0)


def _page(w: World) -> str:
    return f"wiki:{w.home.key}/{w.page_slug}"


async def test_add_repeat_and_remove_read_back_from_the_other_end(db_session: AsyncSession, world: World) -> None:
    w = world
    out = await _call(w, "alex", op="add", ref=_page(w), other_ref=w.seed_key, link_type="documents")
    assert out.startswith(f"Linked: {_page(w)} documents {w.seed_key} (link:"), out
    edge_id = out.rsplit("(", 1)[1].rstrip(")")

    # From the issue's end: made by an agent through Alex's own key, on behalf of Alex.
    (edge,) = await _typed_edges(w, "for_alex", w.seed_key)
    assert (edge["id"], edge["source"], edge["target"], edge["label"]) == (edge_id, _page(w), w.seed_key, "documents")
    provenance = edge["provenance"]
    assert provenance["origin"] == "agent"
    assert provenance["by"] == w.user("alex").login
    assert provenance["on_behalf_of"] == w.user("alex").login

    again = await _call(w, "alex", op="add", ref=w.seed_key, other_ref=_page(w), link_type="implements")
    assert again == f"Already linked as documents ({edge_id}); nothing changed."
    assert await _typed_count(db_session) == 1

    removed = await _call(w, "alex", op="remove", edge=edge_id)
    assert removed.startswith(f"Removed: {_page(w)} documents {w.seed_key}"), removed
    assert await _typed_edges(w, "alex", _page(w)) == []
    nothing = await _call(w, "alex", op="remove", ref=_page(w), other_ref=w.seed_key)
    assert nothing == "No typed link between these items; nothing removed."
    message = await _refused(db_session, w, "alex", op="remove", edge=edge_id)
    assert "Link not found" in message

    added = await audit_rows(db_session, w.user("alex").id, "typed_link_added")
    gone = await audit_rows(db_session, w.user("alex").id, "typed_link_removed")
    assert len(added) == 1 and len(gone) == 1
    for row in (*added, *gone):
        assert row.details["source"] == "mcp"
        assert row.details["tool"] == "link"
        assert row.details["edge"] == edge_id
        assert row.project_id == w.home.id


async def test_an_agent_working_for_a_reader_is_refused(db_session: AsyncSession, world: World) -> None:
    w = world
    message = await _refused(
        db_session, w, "for_dana", op="add", ref=_page(w), other_ref=w.seed_key, link_type="documents"
    )
    assert "may not make this change" in message
    assert w.seed_key not in message and "Seed" not in message
    assert await _typed_count(db_session) == 0
    rows = await refusals(db_session, w.user("for_dana"))
    assert rows and {row.details["reason"] for row in rows} == {REFUSED}
    assert {row.permission for row in rows} == {"manage_wiki"}
    assert await audit_rows(db_session, w.user("for_dana").id, "typed_link_added") == []

    # Dana's own agent may not remove a link Alex's agent made either.
    out = await _call(w, "for_alex", op="add", ref=_page(w), other_ref=w.seed_key, link_type="see_also")
    edge_id = out.rsplit("(", 1)[1].rstrip(")")
    message = await _refused(db_session, w, "for_dana", op="remove", edge=edge_id)
    assert "may not make this change" in message
    (edge,) = await _typed_edges(w, "alex", w.seed_key)
    assert edge["id"] == edge_id
    assert edge["provenance"]["by"] == w.user("for_alex").login
    assert edge["provenance"]["on_behalf_of"] == w.user("alex").login


async def test_a_project_limited_key_is_refused_outside_its_project(db_session: AsyncSession, world: World) -> None:
    w = world
    message = await _refused(
        db_session, w, "alex_away_only", op="add", ref=_page(w), other_ref=w.seed_key, link_type="documents"
    )
    assert w.seed_key not in message
    assert await _typed_count(db_session) == 0
    # The same person's unlimited key may.
    out = await _call(w, "alex", op="add", ref=_page(w), other_ref=w.seed_key, link_type="documents")
    assert out.startswith("Linked:")


async def test_a_hidden_target_is_not_found_and_not_named(db_session: AsyncSession, world: World) -> None:
    w = world
    # Dana's agent may not reach ``away`` at all: its issue answers like a missing one.
    message = await _refused(
        db_session, w, "for_dana", op="add", ref=_page(w), other_ref=w.abroad_key, link_type="documents"
    )
    missing = await _refused(
        db_session, w, "for_dana", op="add", ref=_page(w), other_ref=f"{w.away.key}-999", link_type="documents"
    )
    assert w.abroad_key not in message and "Abroad" not in message
    assert message == missing


async def test_confirm_needs_an_edge_and_an_explicit_link_needs_no_confirmation(
    db_session: AsyncSession, world: World
) -> None:
    w = world
    out = await _call(w, "alex", op="add", ref=_page(w), other_ref=w.seed_key, link_type="documents")
    edge_id = out.rsplit("(", 1)[1].rstrip(")")
    message = await _refused(db_session, w, "alex", op="confirm")
    assert "edge is required" in message
    message = await _refused(db_session, w, "alex", op="confirm", edge=edge_id)
    assert "needs no confirmation" in message
    message = await _refused(db_session, w, "alex", op="reject", edge=edge_id)
    assert "needs no confirmation" in message
    assert len(await _typed_edges(w, "alex", w.seed_key)) == 1
