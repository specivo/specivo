"""``specivo_ai_usage`` op=update, exclude and include by an agent acting for a person.

World: ``on_behalf_ai_usage_world``. Authenticated by API key as a real
client is: an agent whose person may not change the entry gets a tool error,
the entry stays as it was and the refusal is audited; an agent for a person
who may, an autonomous agent and people with their own keys keep working.
"""

from __future__ import annotations

from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from sqlalchemy.ext.asyncio import AsyncSession

from specivo.core.utils import utcnow
from specivo.mcp.auth import mcp_raw_key_var
from specivo.mcp.register.ai_usage import specivo_ai_usage
from tests.integration.mcp_meeting_world import use_test_session  # noqa: F401
from tests.integration.on_behalf_ai_usage_world import COMMENT, REFUSED, World, build_world, new_entry, stored_entry
from tests.integration.on_behalf_writes_world import refusals

pytestmark = [
    pytest.mark.integration,
    pytest.mark.serial,
    pytest.mark.asyncio(loop_scope="function"),
    pytest.mark.usefixtures("tool_engine", "use_test_session"),
]

#: Agents whose person may not change Mia's entry: no ``manage_ai_usage``, cannot see
#: ``seed``, reads only her own entries; and an administrator account whose person may not.
BARRED = ("for_leo", "for_oli", "for_sue", "root_for_vic")
ALLOWED = ("for_mia", "loner")
#: Agents whose person cannot read Mia's entry on ``seed`` (reads only her own usage, cannot see the
#: issue): it is missing for them, as reads bind an agent to its person.
HIDDEN_FROM = frozenset({"for_leo", "for_oli", "for_sue"})


@pytest.fixture
async def world(db_session: AsyncSession) -> World:
    return await build_world(db_session, "OBUM")


async def _call(key: str, **kwargs: Any) -> str:
    token = mcp_raw_key_var.set(key)
    try:
        return await specivo_ai_usage(**kwargs)
    finally:
        mcp_raw_key_var.reset(token)


async def _refused(db: AsyncSession, w: World, who: str, **kwargs: Any) -> None:
    with pytest.raises(ToolError) as exc:
        await _call(w.keys[who], **kwargs)
    # The failed call rolled the shared session back: load the world's rows again.
    for row in (w.project, *w.users.values()):
        await db.refresh(row)
    message = str(exc.value)
    assert ("not found" if who in HIDDEN_FROM else "may not make this change") in message, message
    assert "Seed" not in message


async def _state(db: AsyncSession, entry_id: int) -> tuple[str | None, bool]:
    entry = await stored_entry(db, entry_id)
    assert entry is not None
    return entry.comments, entry.is_excluded


@pytest.mark.parametrize("who", BARRED)
async def test_update_exclude_and_include_are_refused_when_the_person_may_not(
    db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    entry_id = await new_entry(db_session, w, "mia")
    await _refused(db_session, w, who, op="update", entry_id=entry_id, comments="Changed")
    await _refused(db_session, w, who, op="exclude", entry_id=entry_id)
    assert await _state(db_session, entry_id) == (COMMENT, False)

    entry = await stored_entry(db_session, entry_id)
    assert entry is not None
    entry.excluded_at = utcnow()
    await db_session.commit()
    await _refused(db_session, w, who, op="include", entry_id=entry_id)
    assert await _state(db_session, entry_id) == (COMMENT, True)
    if who in HIDDEN_FROM:  # hidden like a missing entry: nothing to audit
        return
    rows = await refusals(db_session, w.user(who))
    assert rows, "the refusal was not audited"
    assert {row.details["reason"] for row in rows} == {REFUSED}
    assert {row.permission for row in rows} == {"manage_ai_usage"}


async def _works(db: AsyncSession, key: str, entry_id: int) -> None:
    await _call(key, op="update", entry_id=entry_id, comments="Changed")
    assert await _state(db, entry_id) == ("Changed", False)
    await _call(key, op="exclude", entry_id=entry_id)
    assert await _state(db, entry_id) == ("Changed", True)
    await _call(key, op="include", entry_id=entry_id)
    assert await _state(db, entry_id) == ("Changed", False)


@pytest.mark.parametrize("who", ALLOWED)
async def test_update_exclude_and_include_work_for_an_agent_of_a_manager_and_an_autonomous_one(
    db_session: AsyncSession, world: World, who: str
) -> None:
    w = world
    await _works(db_session, w.keys[who], await new_entry(db_session, w, "leo"))
    assert await refusals(db_session, w.user(who)) == []


async def test_an_agent_may_change_its_own_entry_when_the_person_logs_usage(
    db_session: AsyncSession, world: World
) -> None:
    w = world
    await _works(db_session, w.keys["for_leo"], await new_entry(db_session, w, "for_leo"))
    assert await refusals(db_session, w.user("for_leo")) == []


async def test_people_with_their_own_keys_keep_their_own_rules(db_session: AsyncSession, world: World) -> None:
    """Mia changes Leo's entry; Leo changes his own and gets his own refusal, not the agents', on Mia's."""
    w = world
    leos = await new_entry(db_session, w, "leo")
    mias = await new_entry(db_session, w, "mia")
    await _works(db_session, w.person_keys["mia"], leos)
    await _works(db_session, w.person_keys["leo"], leos)
    with pytest.raises(ToolError) as exc:
        await _call(w.person_keys["leo"], op="update", entry_id=mias, comments="Changed")
    assert "may not make this change" not in str(exc.value)
    for row in (w.project, *w.users.values()):
        await db_session.refresh(row)
    assert await _state(db_session, mias) == (COMMENT, False)
    assert await refusals(db_session, w.user("leo")) == []
    assert await refusals(db_session, w.user("mia")) == []
